"""Fake cloud provider.

It behaves like the provider in the brief:
- launch_node(type) may raise CapacityUnavailable. Failures come in bursts:
  time is cut into 30-minute slots, and in a slot that is an "outage" for a
  node type, most launches of that type fail (assumption A12).
- A node is ready 4 to 8 minutes after launch. About 3% never become ready;
  the provider reports them failed 15 minutes after launch (A13).
- Billing is per second from launch, with a 10-minute minimum per node.

All randomness is derived from (seed, what, launch number), not from a running
random generator. So the same seed always gives the same result, and a
restarted provider gives the same answers as one that never stopped.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from .clock import SimClock
from .models import NODE_TYPES, NodeState


class CapacityUnavailable(Exception):
    def __init__(self, node_type: str) -> None:
        super().__init__(f"no capacity for {node_type}")
        self.node_type = node_type


class UnknownNode(KeyError):
    pass


@dataclass(frozen=True)
class ProviderConfig:
    seed: int = 7
    boot_min_seconds: int = 240
    boot_max_seconds: int = 480
    never_ready_prob: float = 0.03
    never_ready_after_seconds: int = 900
    outage_slot_seconds: int = 1800
    outage_prob: float = 0.05  # chance that a given slot is an outage for a given type
    fail_prob_in_outage: float = 0.9
    fail_prob_normal: float = 0.01
    min_billing_seconds: int = 600
    # For tests: (node_type, start, end) windows in which every launch of that type fails.
    forced_outages: tuple[tuple[str, int, int], ...] = ()


@dataclass
class ProviderNode:
    id: str
    type: str
    launched_at: int
    ready_at: int | None  # None if it will never become ready
    failed_at: int | None  # when the provider reports a never-ready launch as failed
    terminated_at: int | None = None

    def ended_at(self, now: int) -> int | None:
        """When billing stopped, or None if the node is still billed."""
        ends = [t for t in (self.terminated_at, self.failed_at) if t is not None and t <= now]
        return min(ends) if ends else None

    def state(self, now: int) -> NodeState:
        end = self.ended_at(now)
        if end is not None:
            return NodeState.TERMINATED if end == self.terminated_at else NodeState.FAILED
        if self.ready_at is not None and now >= self.ready_at:
            return NodeState.READY
        return NodeState.BOOTING

    def cost(self, now: int, min_billing_seconds: int) -> float:
        """Bill so far. The 10-minute minimum is added once the node has ended."""
        price = NODE_TYPES[self.type].price_per_hour
        end = self.ended_at(now)
        if end is None:
            return price * (now - self.launched_at) / 3600
        return price * max(end - self.launched_at, min_billing_seconds) / 3600


class FakeProvider:
    def __init__(self, clock: SimClock, config: ProviderConfig | None = None) -> None:
        self.clock = clock
        self.config = config or ProviderConfig()
        self.nodes: dict[str, ProviderNode] = {}
        self.launch_seq = 0  # counts every launch attempt, including failed ones
        # Called after every change. A real provider keeps its own records whether
        # or not the broker is running; store.py uses this to save them at once.
        self.on_change: Callable[[FakeProvider], None] | None = None

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change(self)

    # --- randomness --------------------------------------------------------

    def _rand(self, *parts: object) -> float:
        """A number in [0, 1) fixed by the seed and the parts given."""
        key = "|".join(str(p) for p in (self.config.seed, *parts))
        return random.Random(key).random()

    def in_outage(self, node_type: str, t: int) -> bool:
        if self._forced(node_type, t):
            return True
        slot = t // self.config.outage_slot_seconds
        return self._rand("outage", node_type, slot) < self.config.outage_prob

    # --- the provider API --------------------------------------------------

    def launch_node(self, node_type: str) -> str:
        if node_type not in NODE_TYPES:
            raise ValueError(f"unknown node type {node_type!r}")
        cfg = self.config
        now = self.clock.now
        self.launch_seq += 1
        seq = self.launch_seq

        if self._forced(node_type, now):
            fail_prob = 1.0
        elif self.in_outage(node_type, now):
            fail_prob = cfg.fail_prob_in_outage
        else:
            fail_prob = cfg.fail_prob_normal
        if self._rand("capacity", seq) < fail_prob:
            self._changed()  # launch_seq moved on
            raise CapacityUnavailable(node_type)

        node_id = f"n-{seq:04d}"
        if self._rand("never-ready", seq) < cfg.never_ready_prob:
            ready_at, failed_at = None, now + cfg.never_ready_after_seconds
        else:
            span = cfg.boot_max_seconds - cfg.boot_min_seconds
            ready_at = now + cfg.boot_min_seconds + int(self._rand("boot", seq) * (span + 1))
            failed_at = None
        self.nodes[node_id] = ProviderNode(node_id, node_type, now, ready_at, failed_at)
        self._changed()
        return node_id

    def terminate_node(self, node_id: str) -> None:
        """Stop the node and its billing. Terminating an ended node does nothing."""
        node = self._get(node_id)
        if node.ended_at(self.clock.now) is None:
            node.terminated_at = self.clock.now
            self._changed()

    def last_event_time(self) -> int:
        """Latest time the provider recorded anything. Used to restore the clock."""
        times = [t for n in self.nodes.values() for t in (n.launched_at, n.terminated_at) if t is not None]
        return max(times, default=0)

    def describe(self, node_id: str) -> NodeState:
        return self._get(node_id).state(self.clock.now)

    def ended_at(self, node_id: str) -> int | None:
        """When the node stopped being billed, or None if it still is."""
        return self._get(node_id).ended_at(self.clock.now)

    def next_change(self, node_id: str) -> int | None:
        """When a booting node will become ready or failed; None if it is not booting."""
        node = self._get(node_id)
        if node.state(self.clock.now) is not NodeState.BOOTING:
            return None
        return node.ready_at if node.ready_at is not None else node.failed_at

    def alive_node_ids(self) -> list[str]:
        now = self.clock.now
        return [n.id for n in self.nodes.values() if n.ended_at(now) is None]

    def node_cost(self, node_id: str) -> float:
        return self._get(node_id).cost(self.clock.now, self.config.min_billing_seconds)

    def total_cost(self) -> float:
        return sum(self.node_cost(node_id) for node_id in self.nodes)

    # --- helpers -----------------------------------------------------------

    def _get(self, node_id: str) -> ProviderNode:
        try:
            return self.nodes[node_id]
        except KeyError:
            raise UnknownNode(node_id) from None

    def _forced(self, node_type: str, t: int) -> bool:
        return any(ft == node_type and s <= t < e for ft, s, e in self.config.forced_outages)
