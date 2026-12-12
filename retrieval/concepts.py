"""Everyday words -> the technical words that appear in logs (query expansion).

Each concept is general knowledge about ML job failures, written once, not a rule
for one test question. If a question mentions any trigger, the concept's terms are
added to the question before searching. Triggers and terms are written as plain
words; they go through the same tokenizer as everything else.

Kept deliberately small and readable: in the interview, each line should be easy
to defend as "an engineer would know these mean the same thing".
"""

from __future__ import annotations

from dataclasses import dataclass

from .clean import tokenize


@dataclass(frozen=True)
class Concept:
    name: str
    triggers: tuple[str, ...]  # any of these (a word or a phrase) in the question
    terms: str  # words added to the question


CONCEPTS = [
    Concept("out_of_memory",
            ("memory", "oom", "oomkilled", "137", "vram", "ram", "allocate", "batch size"),
            "out of memory oom oomkilled exit code 137 allocate tensor batch size"),
    Concept("multi_gpu_communication",
            ("nccl", "communicator", "collective", "all-reduce", "allreduce", "all reduce", "rank",
             "multi-gpu", "multi gpu", "distributed", "interconnect", "hang", "hangs", "watchdog"),
            "nccl communicator collective allreduce rank watchdog timeout interconnect"),
    Concept("training_diverged",
            ("nan", "inf", "infinite", "infinity", "diverge", "diverged", "divergence", "blew up",
             "blow up", "exploding", "exploded", "gradient", "gradients", "loss spike"),
            "nan inf infinity divergence diverged loss gradient norm"),
    Concept("disk_full",
            ("disk", "no space", "space left", "out of space", "storage full", "disk full", "scratch",
             "quota", "enospc"),
            "disk space left device scratch usage full write"),
    Concept("image_pull",
            ("image", "registry", "pull", "docker", "container image"),
            "image pull registry docker repository"),
    # Not triggered by 401, 403, "unauthorized" or "credentials": those also appear in
    # registry (image pull) failures, so they would point to the wrong cause. They still
    # match as plain words.
    Concept("token_expired",
            ("token", "jwt", "expired", "expiry"),
            "token expired jwt auth"),
    Concept("data_access",
            ("dataset", "training data", "data file", "file missing", "missing file", "mount",
             "permission", "path"),
            "dataset file not found no such file permission denied mount path"),
    Concept("driver_mismatch",
            ("driver", "cuda version", "cudnn", "libcudnn", "nvidia", "mismatch",
             "undefined symbol", "shared object", "library", "import error", "importerror"),
            "driver nvidia cuda version cudnn libcudnn undefined symbol shared object import"),
    Concept("node_reclaimed",
            ("interruptible", "interrupted", "interruption", "preempted", "preemption", "spot",
             "reclaim", "reclaimed", "taken back", "vanished", "disappeared", "termination",
             "terminated", "evicted", "node lost", "heartbeat"),
            "interruptible interruption termination notice reclaim node terminated lost heartbeat"),
    Concept("slow_response",
            ("timed out", "times out", "timeout", "slow", "no response", "waiting for response"),
            "timed out waiting response"),
]


def _phrase_in(tokens: list[str], phrase: list[str]) -> bool:
    n = len(phrase)
    return n > 0 and any(tokens[i:i + n] == phrase for i in range(len(tokens) - n + 1))


_COMPILED = [(c, [tokenize(t) for t in c.triggers], tokenize(c.terms)) for c in CONCEPTS]


def expand(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Returns (extra tokens to add, names of concepts that matched)."""
    extra: list[str] = []
    matched: list[str] = []
    for concept, triggers, terms in _COMPILED:
        if any(_phrase_in(tokens, trig) for trig in triggers):
            matched.append(concept.name)
            extra.extend(terms)
    return extra, matched
