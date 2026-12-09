import csv
import gzip
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class RecordedOutcome:
    score: float
    cost_usd: Decimal


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    prompt: str
    target: str = ""
    code_prefix: str = ""
    tests: str = ""
    entry_point: str = ""
    recorded: dict[str, RecordedOutcome] | None = None


def _json_rows(path: Path) -> Iterator[dict]:
    open_rows = gzip.open if path.suffix == ".gz" else open
    with open_rows(path, "rt", encoding="utf-8") as source:
        for line in source:
            if line.strip():
                yield json.loads(line, parse_float=Decimal)


def _gsm8k(path: Path) -> Iterator[Case]:
    for index, row in enumerate(_json_rows(path)):
        _, marker, target = row["answer"].rpartition("####")
        if not marker or not target.strip():
            raise ValueError(f"GSM8K case {index} lacks its final answer")
        yield Case(str(index), "math", f"{row['question'].strip()}\nEnd with a line in the form '#### <number>'.",
                   target.strip())


def _humaneval(path: Path) -> Iterator[Case]:
    for row in _json_rows(path):
        if not row["entry_point"].isidentifier():
            raise ValueError(f"Invalid HumanEval entry point for {row['task_id']}")
        prompt = (
            "Complete the Python function below. Return only the code that continues this prefix, "
            "without repeating the prefix or adding Markdown fences.\n\n" + row["prompt"]
        )
        yield Case(row["task_id"], "coding", prompt, code_prefix=row["prompt"],
                   tests=row["test"], entry_point=row["entry_point"])


def _mmlu(path: Path) -> Iterator[Case]:
    files = sorted(path.glob("*_test.csv")) if path.is_dir() else [path]
    for file in files:
        subject = file.stem.removesuffix("_test")
        with file.open(newline="", encoding="utf-8") as source:
            for index, row in enumerate(csv.reader(source)):
                if len(row) != 6 or row[-1] not in {"A", "B", "C", "D"}:
                    raise ValueError(f"Invalid MMLU row in {file.name} at line {index + 1}")
                question, *options, target = row
                choices = "\n".join(f"{letter}. {answer}" for letter, answer in zip("ABCD", options))
                yield Case(f"{subject}/{index}", subject, f"{question}\n{choices}\nEnd with 'Answer: <letter>'.", target)


def _routerbench(path: Path, model_map: dict[str, str]) -> Iterator[Case]:
    if path.suffix == ".csv":
        with path.open(newline="", encoding="utf-8") as source:
            reader = csv.DictReader(source)
            yield from _recorded_rows(reader, model_map)
    else:
        yield from _recorded_rows(_json_rows(path), model_map)


def _recorded_rows(rows: Iterator[dict], model_map: dict[str, str]) -> Iterator[Case]:
    for row in rows:
        recorded = {}
        for model_id, name in model_map.items():
            if name not in row or f"{name}|total_cost" not in row:
                raise ValueError(f"RouterBench has no score and cost columns for {name}")
            raw_score, raw_cost = row[name], row[f"{name}|total_cost"]
            if raw_score is None or raw_cost is None or raw_score == "" or raw_cost == "":
                continue
            score = {"true": 1, "false": 0}.get(str(raw_score).lower(), raw_score)
            score, cost = float(score), Decimal(str(raw_cost))
            if not 0 <= score <= 1 or not cost.is_finite() or cost < 0:
                raise ValueError(f"Invalid RouterBench outcome for {name} on {row['sample_id']}")
            recorded[model_id] = RecordedOutcome(score, cost)
        yield Case(str(row["sample_id"]), row["eval_name"], row["prompt"], recorded=recorded)


def load_cases(name: str, path: Path, model_map: dict[str, str]) -> list[Case]:
    if name == "routerbench":
        if not model_map or (path.suffix not in {".csv", ".jsonl", ".gz"}):
            raise ValueError("RouterBench requires a CSV or JSONL export and at least one --replay-model mapping")
        cases = list(_routerbench(path, model_map))
    else:
        loader = {"gsm8k": _gsm8k, "mmlu": _mmlu, "humaneval": _humaneval}[name]
        cases = list(loader(path))
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("Benchmark data must contain cases with unique IDs")
    return cases
