import asyncio
import gzip
import json
import subprocess
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from fulcrum.config import Settings
from fulcrum.evaluation.__main__ import _measurements, _parser, _run
from fulcrum.evaluation.datasets import Case, RecordedOutcome, load_cases
from fulcrum.evaluation.graders import HumanEvalGrader, gsm8k_grade, mmlu_grade
from fulcrum.evaluation.runner import build_arms, compare, live, replay, summarize
from fulcrum.model_catalog import ModelCatalog, ModelSpec, Provider
from fulcrum.prompt_analysis import ComplexityLevel, PromptAnalysis, TaskType
from fulcrum.providers.types import GenerationResult, TokenUsage
from fulcrum.storage.database import make_engine
from fulcrum.storage.model_performance import MeasuredPerformanceStore, PerformanceMetric


FAST = "mock:fast"
STRONG = "mock:strong"


def test_native_file_formats_and_deterministic_grading(tmp_path):
    math = tmp_path / "test.jsonl"
    math.write_text(json.dumps({"question": "900 + 300?", "answer": "Reasoning\n#### 1,200"}) + "\n")
    case, = load_cases("gsm8k", math, {})
    assert "Reasoning" not in case.prompt
    assert gsm8k_grade(case, "900 plus 300.\n#### $1,200.00") == "pass"
    assert gsm8k_grade(case, "#### 1") == "incorrect"
    assert gsm8k_grade(case, "I think it's 1,200 or 2,000") == "malformed"

    csv = tmp_path / "algebra_test.csv"
    csv.write_text('"Question, with comma",one,two,three,four,B\n')
    case, = load_cases("mmlu", tmp_path, {})
    assert case.group == "algebra"
    assert "B. two" in case.prompt
    assert mmlu_grade(case, "Final selection\nAnswer: (b)") == "pass"
    assert mmlu_grade(case, "C") == "incorrect"
    assert mmlu_grade(case, "A or B") == "malformed"

    human = tmp_path / "HumanEval.jsonl.gz"
    with gzip.open(human, "wt") as source:
        source.write(json.dumps({
            "task_id": "HumanEval/1", "entry_point": "f", "prompt": "def f():\n",
            "test": "def check(candidate):\n    assert candidate() == 1",
        }) + "\n")
    case, = load_cases("humaneval", human, {})
    assert case.entry_point == "f" and "check(candidate)" in case.tests
    assert case.tests not in case.prompt


@pytest.mark.parametrize(("completion", "source_start"), [
    ("    return 1", "def f():\n    return 1"),
    ("```python\ndef f():\n    return 1\n```", "def f():\n    return 1"),
])
def test_humaneval_runs_only_through_sandboxed_worker(completion, source_start, monkeypatch):
    case = Case("id", "coding", "complete f", code_prefix="def f():\n",
                tests="def check(candidate):\n    assert candidate() == 1", entry_point="f")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 42)

    monkeypatch.setattr("fulcrum.evaluation.graders.subprocess.run", run)
    grader = HumanEvalGrader("python:test")
    grader.check_environment()
    assert grader(case, completion) == "pass"
    command, kwargs = calls[-1]
    assert command[:2] == ["docker", "run"]
    assert "--network=none" in command and "--read-only" in command and "--pull=never" in command
    assert "--mount" not in command and "-v" not in command
    assert "65534:65534" in command
    assert kwargs["input"].startswith(source_start)
    assert kwargs["input"].endswith("check(f)\n")


def test_humaneval_removes_timed_out_container_and_propagates_docker_failure(monkeypatch):
    calls = []

    def timed_out(command, **kwargs):
        calls.append(command)
        if command[1] == "run":
            raise subprocess.TimeoutExpired(command, 1)
        return subprocess.CompletedProcess(command, 0)

    case = Case("id", "coding", "code", code_prefix="def f():\n", entry_point="f")
    monkeypatch.setattr("fulcrum.evaluation.graders.subprocess.run", timed_out)
    grader = HumanEvalGrader("python:test")
    assert grader(case, "    pass") == "grading_timeout"
    assert calls[1] == ["docker", "rm", "-f", calls[0][calls[0].index("--name") + 1]]

    monkeypatch.setattr("fulcrum.evaluation.graders.subprocess.run",
                        lambda command, **_: subprocess.CompletedProcess(command, 125))
    with pytest.raises(RuntimeError, match="could not start"):
        grader(case, "    pass")


@pytest.fixture
def catalog():
    def model(price, latency, quality):
        return ModelSpec(
            provider="mock", provider_model=f"test-{price}", context_window_tokens=4096, max_output_tokens=1024,
            input_usd_per_million_tokens=price, output_usd_per_million_tokens=price,
            estimated_p95_latency_ms=latency,
            quality={"factual": {"default": quality}, "general": {"default": quality}},
        )
    return ModelCatalog(models={FAST: model(0, 10, 0.45), STRONG: model(15, 1300, 0.99)})


class Analyzer:
    def analyze(self, prompt):
        return PromptAnalysis(TaskType.FACTUAL, 0.1, ComplexityLevel.EASY, frozenset(), 0, (), ())


def test_routerbench_is_paired_and_scores_missing_recordings_explicitly(tmp_path, catalog):
    data = tmp_path / "routerbench.csv"
    data.write_text(
        "sample_id,eval_name,prompt,fast,fast|total_cost,strong,strong|total_cost\n"
        "1,qa,Question one,False,0.001,True,0.010\n"
        "2,qa,Question two,,,True,0.020\n"
    )
    cases = load_cases("routerbench", data, {FAST: "fast", STRONG: "strong"})
    arms = build_arms(catalog, [FAST, STRONG], Settings(_env_file=None))
    rows = replay(cases, arms, Analyzer(), 512)
    assert len(rows) == 12
    summaries = summarize(rows)
    metrics = {row["arm"]: row for row in summaries}
    assert metrics["router:cost"]["statuses"] == {"incorrect": 1, "missing_recording": 1}
    assert metrics["router:quality"]["pass_rate"] == 1
    assert metrics["router:quality"]["known_cost_usd"] == Decimal("0.030")
    assert metrics["router:quality"]["p95_latency_ms"] is None
    paired = next(row for row in compare(summaries) if row["arm"] == "router:quality" and row["baseline"] == f"fixed:{FAST}")
    assert paired["pass_rate_delta_pp"] == 100
    assert paired["cost_delta_usd"] is None


def test_replay_can_score_with_a_frozen_calibration_database(tmp_path, catalog):
    database = tmp_path / "calibration data.db"
    engine = make_engine(f"sqlite:///{database}")
    try:
        store = MeasuredPerformanceStore(engine, catalog)
        store.initialize()
        store.record(STRONG, TaskType.FACTUAL, ComplexityLevel.EASY,
                     PerformanceMetric.P95_LATENCY_MS, value=1, sample_count=20)
    finally:
        engine.dispose()
    arms = build_arms(catalog, [FAST, STRONG], Settings(_env_file=None))
    samples = {FAST: RecordedOutcome(0, Decimal(0)), STRONG: RecordedOutcome(1, Decimal("0.01"))}
    case = Case("sample", "factual", "What is the capital of France?", recorded=samples)
    with _measurements(database, catalog) as measure:
        rows = replay([case], arms, Analyzer(), 512, measure)
    speed = next(row for row in rows if row.arm == "router:speed")
    assert speed.selected_model == STRONG
    assert speed.latency_source == "measured"
    fixed = next(row for row in rows if row.arm == f"fixed:{STRONG}")
    assert fixed.measured_latency_candidates == 0


def test_live_arms_share_the_prompt_and_apply_grading_to_actual_answers(catalog):
    class ProviderStub:
        capabilities = frozenset()

        def __init__(self):
            self.calls = []

        async def generate(self, request):
            self.calls.append(request)
            final = "Answer: B" if request.model == "test-15" else "Answer: A"
            return GenerationResult(final, "stop", TokenUsage(6, 2, 8))

    provider = ProviderStub()
    arms = build_arms(catalog, [FAST, STRONG], Settings(_env_file=None), {Provider.MOCK: provider})
    cases = [Case("a", "general", "same benchmark prompt", "B")]
    results = asyncio.run(live(cases, arms, Analyzer(), mmlu_grade, 512, 42))
    assert len(provider.calls) == len(results) == 6
    assert {call.messages[0].content for call in provider.calls} == {cases[0].prompt}
    for result in results:
        assert result.latency_ms is not None and result.attempts == 1
        assert result.selected_model == result.served_model
        assert result.status == ("pass" if result.served_model == STRONG else "incorrect")
    assert next(row for row in results if row.arm == f"fixed:{STRONG}").cost_usd == Decimal("0.00012")


def test_cli_uses_the_seed_and_serializes_model_ids(tmp_path, monkeypatch):
    source = tmp_path / "math.jsonl"
    source.write_text("".join(json.dumps({"question": f"What is {i}+1?", "answer": f"#### {i+1}"}) + "\n" for i in range(10)))
    monkeypatch.setattr("fulcrum.evaluation.__main__.Settings", lambda: Settings(_env_file=None))
    args = _parser().parse_args(["gsm8k", str(source), "--fixed", FAST, "--fixed", "mock:reasoning", "--limit", "3"])
    report = asyncio.run(_run(args))
    assert report["case_count"] == 3
    assert len(report["comparisons"]) == 8
    assert report["case_fingerprint_sha256"] == asyncio.run(_run(args))["case_fingerprint_sha256"]
    assert set(report["models"]) == {FAST, "mock:reasoning"}
