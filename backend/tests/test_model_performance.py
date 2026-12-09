import pytest

from fulcrum.model_catalog import ModelCatalog, load_model_catalog
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.database import make_engine
from fulcrum.storage.model_performance import MeasuredPerformanceStore, PerformanceMetric


_MODEL_ID = "mock:fast"
_TASK = TaskType.CODING
_LEVEL = ComplexityLevel.HARD


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    monkeypatch.delenv("FULCRUM_MODEL_CATALOG_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    return load_model_catalog()


@pytest.fixture
def database_url(tmp_path):
    return f"sqlite:///{tmp_path / 'performance.db'}"


@pytest.fixture
def store(catalog, database_url):
    engine = make_engine(database_url)
    try:
        store = MeasuredPerformanceStore(engine, catalog)
        store.initialize()
        yield store
    finally:
        engine.dispose()


def test_measurements_and_initial_estimates_remain_separate(catalog, store, database_url):
    baseline = catalog.performance_for(_MODEL_ID, _TASK, _LEVEL)
    assert baseline.p95_latency_ms.value == 10
    assert baseline.p95_latency_ms.source == "estimate"
    assert baseline.quality.value == 0.30

    store.record(_MODEL_ID, _TASK, _LEVEL, PerformanceMetric.P95_LATENCY_MS, value=40, sample_count=23)
    store.record(_MODEL_ID, _TASK, _LEVEL, PerformanceMetric.QUALITY, value=0.45, sample_count=2)
    partial = catalog.performance_for(
        _MODEL_ID, _TASK, _LEVEL, measurements=store.latest(_MODEL_ID, _TASK, _LEVEL)
    )
    assert partial.p95_latency_ms.source == "measured"
    assert partial.p95_latency_ms.value == 40
    assert partial.p95_latency_ms.sample_count == 23
    assert partial.quality == baseline.quality

    store.record(_MODEL_ID, _TASK, _LEVEL, PerformanceMetric.QUALITY, value=0.0, sample_count=7)
    reopened_engine = make_engine(database_url)
    try:
        reloaded = MeasuredPerformanceStore(reopened_engine, catalog)
        measurements = reloaded.latest(_MODEL_ID, _TASK, _LEVEL)
    finally:
        reopened_engine.dispose()

    updated = catalog.performance_for(_MODEL_ID, _TASK, _LEVEL, measurements=measurements)
    assert updated.quality.value == 0
    assert updated.quality.source == "measured"
    assert updated.quality.sample_count == 7
    assert catalog.performance_for(_MODEL_ID, _TASK, _LEVEL) == baseline


def test_measurements_are_scoped_to_model_task_complexity_and_provider_model(catalog, store, database_url):
    store.record(_MODEL_ID, _TASK, _LEVEL, PerformanceMetric.QUALITY, value=0.70, sample_count=20)

    for model_id, task, level in (
        ("mock:reasoning", _TASK, _LEVEL),
        (_MODEL_ID, TaskType.WRITING, _LEVEL),
        (_MODEL_ID, _TASK, ComplexityLevel.MEDIUM),
    ):
        assert store.latest(model_id, task, level).quality is None

    models = {model_id: model.model_dump() for model_id, model in catalog.models.items()}
    models[_MODEL_ID]["provider_model"] = "new-model-version"
    changed = ModelCatalog.model_validate({"models": models})
    engine = make_engine(database_url)
    try:
        assert MeasuredPerformanceStore(engine, changed).latest(_MODEL_ID, _TASK, _LEVEL).quality is None
    finally:
        engine.dispose()


def test_unknown_quality_is_distinct_from_zero(catalog, store):
    result = catalog.performance_for(
        _MODEL_ID, TaskType.DATA_ANALYSIS, _LEVEL,
        measurements=store.latest(_MODEL_ID, TaskType.DATA_ANALYSIS, _LEVEL),
    )

    assert result.quality.value is None
    assert result.quality.source == "unknown"


@pytest.mark.parametrize(("metric", "value", "samples"), [
    (PerformanceMetric.QUALITY, 1.1, 8),
    (PerformanceMetric.QUALITY, float("nan"), 8),
    (PerformanceMetric.QUALITY, True, 8),
    (PerformanceMetric.QUALITY, 0.7, 0),
    (PerformanceMetric.P95_LATENCY_MS, 0, 8),
    (PerformanceMetric.P95_LATENCY_MS, 18, True),
    (PerformanceMetric.P95_LATENCY_MS, float("inf"), 8),
])
def test_invalid_measurements_are_rejected_without_writing(store, metric, value, samples):
    with pytest.raises(ValueError):
        store.record(_MODEL_ID, _TASK, _LEVEL, metric, value=value, sample_count=samples)

    result = store.latest(_MODEL_ID, _TASK, _LEVEL)
    assert result.p95_latency_ms is None
    assert result.quality is None
