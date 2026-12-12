"""Evaluate failure search: precision at 3 and 5, and no-answer accuracy.

    uv run python -m retrieval.evaluate

Precision at k, as the brief defines it: for each question with relevant logs, the
share of the top k results whose id is in expected_ids; averaged over those questions.
No-answer accuracy: the share of questions with no relevant logs that return nothing.

Two question sets:
- docs/01c_retrieval_queries.jsonl: the 24 labelled questions from the brief.
- retrieval/extra_queries.jsonl: 27 questions we wrote after building the search,
  with new wording, pasted logs and hard no-answer questions. A sanity check that the
  method is not fitted to the 24; not a true held-out set, since we wrote it.

Also reports the same numbers with the cause boost off and with concepts off,
to show what each part adds.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

from .index import FailureIndex, SearchSettings

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "docs" / "01b_failure_logs.jsonl"
QUESTION_SETS = {
    "labelled (brief)": ROOT / "docs" / "01c_retrieval_queries.jsonl",
    "extra (ours)": ROOT / "retrieval" / "extra_queries.jsonl",
}


def load_questions(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def evaluate(index: FailureIndex, questions: list[dict]) -> dict:
    p3, p5, no_answer, misses = [], [], [], []
    for q in questions:
        found = index.search(q["query"], k=5)
        ids = [r["id"] for r in found.results]
        expected = set(q["expected_ids"])
        if expected:
            p3.append(sum(i in expected for i in ids[:3]) / 3)
            p5.append(sum(i in expected for i in ids[:5]) / 5)
            if p5[-1] < 1:
                misses.append((q["qid"], q["query"], ids))
        else:
            no_answer.append(not ids)
            if ids:
                misses.append((q["qid"], q["query"], ids))
    return {
        "p_at_3": sum(p3) / len(p3) if p3 else None,
        "p_at_5": sum(p5) / len(p5) if p5 else None,
        "no_answer_accuracy": sum(no_answer) / len(no_answer) if no_answer else None,
        "questions_with_answers": len(p3),
        "questions_without": len(no_answer),
        "misses": misses,
    }


def main() -> int:
    variants = {
        "full": SearchSettings(),
        "no cause boost": replace(SearchSettings(), cause_boost=0.0),
        "no concepts": replace(SearchSettings(), use_concepts=False),
    }
    print(f"{'question set':<18} {'variant':<16} {'P@3':>6} {'P@5':>6} {'no-answer':>10}")
    full_results = {}
    for set_name, path in QUESTION_SETS.items():
        questions = load_questions(path)
        for variant, settings in variants.items():
            res = evaluate(FailureIndex.from_jsonl(LOGS, settings), questions)
            if variant == "full":
                full_results[set_name] = res
            print(f"{set_name:<18} {variant:<16} {res['p_at_3']:>6.3f} {res['p_at_5']:>6.3f} "
                  f"{res['no_answer_accuracy']:>10.3f}")
    for set_name, res in full_results.items():
        for qid, query, ids in res["misses"]:
            print(f"miss in {set_name}: {qid} {query!r} -> {ids}")
    labelled = full_results["labelled (brief)"]
    return 0 if labelled["p_at_3"] >= 0.9 and labelled["p_at_5"] >= 0.9 else 1


if __name__ == "__main__":
    sys.exit(main())
