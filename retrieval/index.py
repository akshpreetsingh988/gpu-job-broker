"""Search index over past failures. PLAN.md section 7, assumptions A32-A36.

Pipeline for each past failure, done once when the index is built:
1. Redact secrets (A35).
2. Drop noise lines: line patterns seen with 3 or more different causes, such as
   heartbeats and epoch starts (A34). The rule is learned from the data, not from
   the log level, so a WARN line that points to one cause is kept.
3. Tokenize the remaining lines plus the recorded resolution, and index them with BM25.
4. Group failures by cause: the same resolution text means the same cause (A32).
   Failures with no recorded resolution are put in the group of their most similar
   failure, marked as inferred (A33).

Search, for a question or a pasted log:
1. Clean it the same way; expand everyday words with concept groups (concepts.py).
2. Score each failure with BM25.
3. If even the best score is low, return nothing: no confident match (A36).
4. Boost by cause: each failure's score is blended with the best score in its cause
   group, so the top results are filled with the same cause. `cause_boost` = 0
   switches this off, and the evaluation reports both.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .clean import line_pattern, redact, tokenize
from .concepts import expand

NONE_RECORDED = "none recorded"


@dataclass(frozen=True)
class SearchSettings:
    cause_boost: float = 0.5  # 0 = plain BM25; 1 = rank by cause group only
    # Below this best BM25 score, there is no confident match and nothing is returned (A36).
    # On the 51 questions we have, no-answer questions score at most 4.07 and answerable
    # ones at least 11.0. 6.0 sits about midway on a ratio scale, rounded down to favour
    # answering: an empty answer to a real question is worse than extra results.
    min_score: float = 6.0
    noise_min_causes: int = 3  # a line pattern seen with this many causes is noise (A34)
    use_concepts: bool = True
    k1: float = 1.5
    b: float = 0.75


@dataclass
class Failure:
    id: str
    team: str
    log: str  # original log, secrets redacted
    resolution: str  # as recorded; "" if none
    cause_lines: list[str]  # the lines kept after noise removal
    tokens: list[str]
    cause: str | None = None  # cause group key
    cause_inferred: bool = False
    conflicting_resolutions: list[str] = field(default_factory=list)


class BM25:
    """Okapi BM25. A term scores higher when it is rare across documents (idf) and
    frequent in this document, with diminishing returns and a length correction."""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = [len(d) for d in docs]
        self.avg_len = sum(self.len) / len(docs) if docs else 0.0
        df = Counter(term for d in docs for term in set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = []
        for tf, length in zip(self.tf, self.len):
            s = 0.0
            for term in set(query):
                f = tf.get(term, 0)
                if f:
                    norm = self.k1 * (1 - self.b + self.b * length / self.avg_len)
                    s += self.idf[term] * f * (self.k1 + 1) / (f + norm)
            out.append(s)
        return out


@dataclass
class SearchResult:
    results: list[dict]
    matched_concepts: list[str]
    best_score: float
    answered: bool


class FailureIndex:
    def __init__(self, records: list[dict], settings: SearchSettings | None = None) -> None:
        self.settings = s = settings or SearchSettings()

        # 1-2. Redact, then learn which line patterns are noise.
        logs = {r["id"]: redact(r.get("log") or "") for r in records}
        causes_per_pattern: dict[str, set[str]] = defaultdict(set)
        for r in records:
            if r.get("resolution"):
                for line in logs[r["id"]].splitlines():
                    causes_per_pattern[line_pattern(line)].add(r["resolution"])
        self.noise_patterns = {p for p, c in causes_per_pattern.items() if len(c) >= s.noise_min_causes}

        # 3. Index.
        self.failures: list[Failure] = []
        for r in records:
            kept = self._signal_lines(logs[r["id"]])
            resolution = (r.get("resolution") or "").strip()
            self.failures.append(Failure(
                id=r["id"], team=r.get("team", ""), log=logs[r["id"]], resolution=resolution,
                cause_lines=kept, tokens=tokenize(" ".join(kept) + " " + resolution),
                cause=resolution or None,
            ))
        self.bm25 = BM25([f.tokens for f in self.failures], s.k1, s.b)

        # 4. Failures without a resolution join the cause of their most similar failure.
        for f in self.failures:
            if f.cause is None:
                scores = self.bm25.scores(tokenize(" ".join(f.cause_lines)))
                ranked = sorted(((sc, o) for sc, o in zip(scores, self.failures) if o.cause and o is not f),
                                key=lambda x: -x[0])
                if ranked and ranked[0][0] > 0:
                    f.cause, f.cause_inferred = ranked[0][1].cause, True

        # Same log text recorded with different fixes (F900 / F901): flag it.
        by_text: dict[str, list[Failure]] = defaultdict(list)
        for f in self.failures:
            by_text[line_pattern(" ".join(f.cause_lines))].append(f)
        for group in by_text.values():
            fixes = {g.resolution for g in group if g.resolution}
            if len(fixes) > 1:
                for g in group:
                    g.conflicting_resolutions = sorted(fixes - {g.resolution})

    @classmethod
    def from_jsonl(cls, path: str | Path, settings: SearchSettings | None = None) -> FailureIndex:
        records = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    records.append(json.loads(line))
        return cls(records, settings)

    def _signal_lines(self, text: str) -> list[str]:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return [ln for ln in lines if line_pattern(ln) not in self.noise_patterns]

    def query_tokens(self, text: str) -> tuple[list[str], list[str]]:
        tokens = tokenize(" ".join(self._signal_lines(redact(text))))
        if not self.settings.use_concepts:
            return tokens, []
        extra, concepts = expand(tokens)
        return tokens + extra, concepts

    def search(self, text: str, k: int = 5) -> SearchResult:
        s = self.settings
        tokens, concepts = self.query_tokens(text)
        scores = self.bm25.scores(tokens) if tokens else [0.0] * len(self.failures)
        best = max(scores, default=0.0)
        if best <= 0 or best < s.min_score:
            return SearchResult([], concepts, best, answered=False)

        cause_best: dict[str, float] = defaultdict(float)
        for f, sc in zip(self.failures, scores):
            if f.cause:
                cause_best[f.cause] = max(cause_best[f.cause], sc)

        def final(f: Failure, sc: float) -> float:
            group = cause_best[f.cause] if f.cause else sc
            return ((1 - s.cause_boost) * sc + s.cause_boost * group) / best

        ranked = sorted(zip(self.failures, scores), key=lambda x: (-final(*x), -x[1], x[0].id))
        results = [self._result(f, final(f, sc)) for f, sc in ranked[:k] if sc > 0 or final(f, sc) > 0]
        return SearchResult(results, concepts, best, answered=True)

    def _result(self, f: Failure, score: float) -> dict:
        out = {
            "id": f.id,
            "team": f.team,
            "score": round(score, 4),
            "cause_lines": f.cause_lines,
            "log": f.log,
            "resolution": f.resolution or NONE_RECORDED,
        }
        if not f.resolution and f.cause_inferred:
            out["suggested_resolution"] = f.cause
            out["suggestion_type"] = "inferred"
        if f.conflicting_resolutions:
            out["conflicting_resolutions"] = f.conflicting_resolutions
        return out
