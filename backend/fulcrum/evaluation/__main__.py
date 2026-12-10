import argparse
import asyncio
import hashlib
import json
import subprocess
from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal
from functools import cache
from pathlib import Path
from random import Random
from uuid import UUID

import httpx2
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.config import Settings
from fulcrum.model_catalog import ModelCatalog, load_model_catalog
from fulcrum.prompt_analysis import HeuristicPromptAnalyzer, create_prompt_analyzer
from fulcrum.providers.registry import make_providers
from fulcrum.storage.benchmarks import BenchmarkStore
from fulcrum.storage.database import make_engine
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.routing_history import RoutingHistoryStore
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID
from fulcrum.workspaces.store import workspaces

from .datasets import load_cases
from .graders import HumanEvalGrader, gsm8k_grade, mmlu_grade
from .reports import BenchmarkReport
from .runner import build_arms, compare, live, replay, summarize


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compare Fulcrum routing modes with fixed models on one benchmark.")
    parser.add_argument("benchmark", choices=["gsm8k", "humaneval", "mmlu", "routerbench"])
    parser.add_argument("data", type=Path, help="Local benchmark file or MMLU test CSV directory")
    parser.add_argument("--fixed", action="append", required=True, metavar="MODEL_ID", help="Fixed baseline. Repeatable.")
    parser.add_argument("--model", action="append", metavar="MODEL_ID", help="Restrict the live model pool. Repeatable.")
    parser.add_argument("--catalog", type=Path, help="Model catalog TOML override")
    parser.add_argument("--replay-model", action="append", default=[], metavar="MODEL_ID=COLUMN", help="RouterBench model mapping. Repeatable.")
    parser.add_argument("--limit", type=int, default=20, help="Number of sampled cases. Use 0 for all cases.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-output-tokens", type=int, default=512)
    parser.add_argument("--human-eval-image", default="python:3.11-slim")
    parser.add_argument("--measurements-db", type=Path, help="Optional SQLite snapshot from separate calibration traffic")
    parser.add_argument("--output", type=Path, help="Write full JSON report to this path instead of stdout")
    parser.add_argument("--workspace-id", type=UUID, default=UUID(LEGACY_WORKSPACE_ID),
                        help="Workspace for saved runs and calibration snapshots. Defaults to the migrated workspace.")
    parser.add_argument("--save-run", action="store_true", help="Save the summary to the configured dashboard database")
    return parser


def _model_map(values: list[str]) -> dict[str, str]:
    mapping = {}
    for value in values:
        model_id, separator, column = value.partition("=")
        if not separator or not model_id or not column or model_id in mapping or column in mapping.values():
            raise ValueError("Each --replay-model must map a distinct catalog model ID to a distinct dataset column")
        mapping[model_id] = column
    return mapping


def _pool(catalog: ModelCatalog, ids: list[str] | None, available) -> ModelCatalog:
    enabled = {key: model for key, model in catalog.enabled_models().items() if model.provider in available}
    selected = ids or list(enabled)
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= enabled.keys():
        raise ValueError("The model pool must contain distinct enabled models with configured adapters or replay mappings")
    return ModelCatalog(models={model_id: enabled[model_id] for model_id in selected})


@contextmanager
def _measurements(path: Path | None, catalog: ModelCatalog, workspace_id: str = LEGACY_WORKSPACE_ID):
    if path is None:
        yield None
        return
    if not path.is_file():
        raise ValueError("The calibration database must be an existing SQLite file")
    engine = make_engine(f"sqlite:///{path.resolve().as_uri()}?mode=ro&uri=true")
    try:
        lookup = MeasuredPerformanceStore(engine, catalog, workspace_id).lookup(RoutingHistoryStore(engine, workspace_id))
        if lookup is None:
            raise ValueError("The calibration database has no Fulcrum measurements or history")
        yield cache(lookup)
    finally:
        engine.dispose()


async def _run(args) -> dict:
    settings = Settings()
    catalog = load_model_catalog(path=args.catalog, settings=settings)
    mapping = _model_map(args.replay_model)
    cases = load_cases(args.benchmark, args.data, mapping)
    if args.limit and len(cases) > args.limit:
        cases = Random(args.seed).sample(cases, args.limit)

    if args.benchmark == "routerbench":
        if args.model:
            raise ValueError("Use --replay-model to define the complete RouterBench pool")
        pool = _pool(catalog, list(mapping), {model.provider for model in catalog.models.values()})
        arms = build_arms(pool, args.fixed, settings)
        with _measurements(args.measurements_db, pool, str(args.workspace_id)) as measure:
            results = replay(cases, arms, HeuristicPromptAnalyzer(), args.max_output_tokens, measure)
    else:
        if mapping:
            raise ValueError("--replay-model is only available for RouterBench")
        if args.benchmark == "humaneval":
            grader = HumanEvalGrader(args.human_eval_image)
            grader.check_environment()
        else:
            grader = gsm8k_grade if args.benchmark == "gsm8k" else mmlu_grade

        async with httpx2.AsyncClient() as client:
            providers = make_providers(settings, client)
            pool = _pool(catalog, args.model, providers)
            arms = build_arms(pool, args.fixed, settings, providers)
            with create_prompt_analyzer(settings) as analyzer, _measurements(args.measurements_db, pool, str(args.workspace_id)) as measure:
                results = await live(cases, arms, analyzer, grader, args.max_output_tokens, args.seed, measure)

    summaries = summarize(results)
    fingerprint = hashlib.sha256()
    for case in cases:
        fingerprint.update(json.dumps(asdict(case), sort_keys=True, default=str).encode())
        fingerprint.update(b"\n")
    return {
        "benchmark": args.benchmark,
        "execution": "replay" if mapping else "live",
        "seed": args.seed,
        "max_output_tokens": args.max_output_tokens,
        "normalization": "eligible-median-ratio",
        "calibration_database_used": args.measurements_db is not None,
        "case_count": len(cases),
        "case_fingerprint_sha256": fingerprint.hexdigest(),
        "models": pool.model_dump(mode="json")["models"],
        "replay_model_map": mapping,
        "summaries": summaries,
        "comparisons": compare(summaries),
        "results": [asdict(result) for result in results],
    }


def _encode(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.limit < 0 or args.max_output_tokens < 1:
        parser.error("Use a nonnegative --limit and a positive --max-output-tokens")
    if args.output and args.output.exists():
        parser.error("Choose a new output path")
    try:
        report = asyncio.run(_run(args))
        output = json.dumps(report, indent=2, default=_encode) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as destination:
                destination.write(output)
        else:
            print(output, end="")
        if args.save_run:
            engine = make_engine(Settings().database_url)
            try:
                workspace_id = str(args.workspace_id)
                with engine.connect() as connection:
                    if connection.scalar(select(workspaces.c.id).where(workspaces.c.id == workspace_id)) is None:
                        raise ValueError("Workspace was not found. Run the workspace migration or select an existing workspace.")
                BenchmarkStore(engine, workspace_id).save(BenchmarkReport.model_validate(report))
            finally:
                engine.dispose()
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError, SQLAlchemyError) as error:
        parser.exit(2, f"Benchmark failed: {error}\n")


if __name__ == "__main__":
    main()
