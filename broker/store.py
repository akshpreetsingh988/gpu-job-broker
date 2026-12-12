"""Saving and loading state in SQLite (requirement 7: restart safety).

Two separate database files, because they stand for two separate systems:

- The broker's file: jobs, nodes, the simulated time, counters and launch back-off.
  Saved in one transaction after each request, so it is never half written.
- The fake provider's file: its nodes and launch counter. Saved after every launch
  and terminate, as a real provider would keep its own records whether or not the
  broker is running. That is what makes a crash between "provider launched a node"
  and "broker saved it" possible, and `Engine.reconcile_with_provider` handles it.

Costs are not stored separately: they are worked out from job and node times
(and the provider's records), which are all saved here. So cost history survives too.

Settings (`Config`, `ProviderConfig`) come from code, not from the database.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import fields
from enum import Enum
from pathlib import Path

from .clock import SimClock
from .engine import Engine
from .models import Config, Job, JobStatus, Node, NodeState, Priority
from .provider import FakeProvider, ProviderConfig, ProviderNode


def _connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # The HTTP API calls us from worker threads, one request at a time under a lock (api.py).
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _columns(cls) -> list[str]:
    return [f.name for f in fields(cls)]


def _create_table(conn: sqlite3.Connection, name: str, cls) -> None:
    cols = ", ".join(f"{c} PRIMARY KEY" if c == "id" else c for c in _columns(cls))
    conn.execute(f"CREATE TABLE IF NOT EXISTS {name} ({cols})")


def _row(obj) -> tuple:
    return tuple(v.value if isinstance(v, Enum) else v for v in (getattr(obj, c) for c in _columns(type(obj))))


def _upsert(conn: sqlite3.Connection, name: str, cls, objects) -> None:
    cols = _columns(cls)
    sql = f"INSERT OR REPLACE INTO {name} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    conn.executemany(sql, [_row(o) for o in objects])


class ProviderStore:
    def __init__(self, path: str | Path) -> None:
        self.conn = _connect(path)
        with self.conn:
            _create_table(self.conn, "provider_nodes", ProviderNode)
            self.conn.execute("CREATE TABLE IF NOT EXISTS provider_meta (key PRIMARY KEY, value)")

    def save(self, provider: FakeProvider) -> None:
        with self.conn:
            _upsert(self.conn, "provider_nodes", ProviderNode, provider.nodes.values())
            self.conn.execute("INSERT OR REPLACE INTO provider_meta VALUES ('launch_seq', ?)", (provider.launch_seq,))

    def load_into(self, provider: FakeProvider) -> None:
        for row in self.conn.execute("SELECT * FROM provider_nodes"):
            provider.nodes[row["id"]] = ProviderNode(**dict(row))
        row = self.conn.execute("SELECT value FROM provider_meta WHERE key = 'launch_seq'").fetchone()
        provider.launch_seq = row["value"] if row else 0

    def attach(self, provider: FakeProvider) -> None:
        """Save the provider after every change it makes."""
        provider.on_change = self.save

    def close(self) -> None:
        self.conn.close()


class BrokerStore:
    def __init__(self, path: str | Path) -> None:
        self.conn = _connect(path)
        with self.conn:
            _create_table(self.conn, "jobs", Job)
            _create_table(self.conn, "nodes", Node)
            self.conn.execute("CREATE TABLE IF NOT EXISTS meta (key PRIMARY KEY, value)")
            # The database itself refuses a second job with the same team and key (A1).
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_key ON jobs (team, client_key)")

    def save(self, engine: Engine) -> None:
        meta = {
            "now": engine.now,
            "job_seq": engine.job_seq,
            "backoff": json.dumps(engine.backoff),
            "stats": json.dumps(dict(engine.stats)),
        }
        with self.conn:  # one transaction: all of it is saved, or none of it
            _upsert(self.conn, "jobs", Job, engine.jobs.values())
            _upsert(self.conn, "nodes", Node, engine.nodes.values())
            self.conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", meta.items())

    def is_empty(self) -> bool:
        return self.conn.execute("SELECT 1 FROM meta WHERE key = 'now'").fetchone() is None

    def load_into(self, engine: Engine) -> None:
        meta = {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM meta")}
        engine.job_seq = meta["job_seq"]
        engine.backoff = {k: tuple(v) for k, v in json.loads(meta["backoff"]).items()}
        engine.stats.update(json.loads(meta["stats"]))
        for row in self.conn.execute("SELECT * FROM jobs"):
            data = dict(row)
            data["priority"] = Priority(data["priority"])
            data["status"] = JobStatus(data["status"])
            data["sim_outcome"] = JobStatus(data["sim_outcome"])
            engine.jobs[data["id"]] = Job(**data)
        for row in self.conn.execute("SELECT * FROM nodes"):
            data = dict(row)
            data["state"] = NodeState(data["state"])
            engine.nodes[data["id"]] = Node(**data)
        engine.rebuild_indexes()

    def saved_time(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'now'").fetchone()
        return row["value"] if row else 0

    def close(self) -> None:
        self.conn.close()
        if self.provider_store is not None:
            self.provider_store.close()

    provider_store: ProviderStore | None = None


def open_engine(
    broker_db: str | Path,
    provider_db: str | Path,
    config: Config | None = None,
    provider_config: ProviderConfig | None = None,
    start_time: int = 0,
) -> tuple[Engine, BrokerStore]:
    """Start the broker: load saved state if there is any, else start fresh at start_time.

    After a restart, simulated time resumes where it stopped (the brief). If the
    provider recorded something later than the broker's last save (a crash in
    between), time resumes from the provider's latest record instead.
    """
    broker_store = BrokerStore(broker_db)
    provider_store = ProviderStore(provider_db)
    broker_store.provider_store = provider_store  # closed together

    clock = SimClock(start_time)
    provider = FakeProvider(clock, provider_config)
    provider_store.load_into(provider)
    engine = Engine(clock, provider, config)

    if broker_store.is_empty():
        clock.advance_to(max(start_time, provider.last_event_time()))
    else:
        clock.now = max(broker_store.saved_time(), provider.last_event_time())
        broker_store.load_into(engine)
    provider_store.attach(provider)
    engine.reconcile_with_provider()
    broker_store.save(engine)
    return engine, broker_store
