"""Failure search (role track)."""

import json

import pytest

from retrieval.clean import redact, stem, tokenize
from retrieval.evaluate import LOGS, QUESTION_SETS, evaluate, load_questions
from retrieval.index import NONE_RECORDED, FailureIndex


@pytest.fixture(scope="module")
def index():
    return FailureIndex.from_jsonl(LOGS)


@pytest.mark.parametrize("set_name", list(QUESTION_SETS))
def test_precision_and_no_answer(index, set_name):
    res = evaluate(index, load_questions(QUESTION_SETS[set_name]))
    assert res["p_at_3"] >= 0.95 and res["p_at_5"] >= 0.95, res["misses"]
    assert res["no_answer_accuracy"] == 1.0, res["misses"]


def test_tokenizer_handles_log_words():
    assert tokenize("torch.cuda.OutOfMemoryError") == ["torch", "cuda", "out", "memory", "error"]
    assert "nan" in tokenize("loss is NaN")
    assert "137" in tokenize("exit code 137") and "7278" not in tokenize("at step 7278")
    assert stem("expired") == stem("expire") == stem("expires")
    assert stem("running") == "run"


def test_noise_lines_are_learned_from_the_data(index):
    noise = index.noise_patterns
    assert "debug heartbeat ok" in noise
    assert "warn slow dataloader: N ms per batch" in noise  # WARN, but seen with every cause
    assert "info retrying" not in noise  # seen with only 2 causes: kept


def test_secrets_never_appear_in_results(index):
    for query in ["node received termination notice", "permission denied labels.csv",
                  "torch requires CUDA 12.1 but runtime reports 11.8"]:
        out = json.dumps(index.search(query, k=10).results)
        assert "EXAMPLE-NOT-A-REAL-TOKEN" not in out and "example-password" not in out
        assert "[REDACTED]" in out or "Bearer" not in out


def test_redact():
    assert redact("Authorization: Bearer abc123def456") == "Authorization: Bearer [REDACTED]"
    assert redact("SERVICE_PASSWORD=hunter22") == "SERVICE_PASSWORD=[REDACTED]"
    assert redact("401 Unauthorized: token expired") == "401 Unauthorized: token expired"


def test_failure_without_resolution_gets_an_inferred_suggestion(index):
    results = index.search("Container exited with code 137 (OOMKilled)", k=9).results
    f911 = next(r for r in results if r["id"] == "F911")
    assert f911["resolution"] == NONE_RECORDED
    assert f911["suggestion_type"] == "inferred"
    assert f911["suggested_resolution"].startswith("Reduce batch size")


def test_same_log_with_different_fixes_is_flagged(index):
    results = {r["id"]: r for r in index.search("Timed out waiting for response (30000 ms)").results}
    assert {"F900", "F901"} <= set(results)
    assert results["F900"]["conflicting_resolutions"] == [results["F901"]["resolution"]]


def test_pasted_log_with_only_noise_returns_nothing(index):
    assert index.search("INFO epoch 4 started\nDEBUG heartbeat ok").results == []


def test_empty_query_returns_nothing(index):
    assert index.search("").results == []
