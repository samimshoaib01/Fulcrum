from decimal import Decimal

import pytest

from fulcrum.model_catalog import CatalogError, MeasuredValue, ModelMeasurements, Provider, load_model_catalog
from fulcrum.prompt_analysis import Capability, ComplexityLevel, TaskType


_CUSTOM_CATALOG = """[models."mock:example"]
provider = "mock"
provider_model = "mock-example"
enabled = false
capabilities = ["structured_output"]
context_window_tokens = 4096
max_output_tokens = 1024
input_usd_per_million_tokens = "0.15"
output_usd_per_million_tokens = "0.60"
estimated_p95_latency_ms = 250
quality.coding = { default = 0.68, hard = 0.0 }
quality.summarization = { easy = 0.9 }
"""


def test_bundled_catalog_covers_all_providers(monkeypatch, tmp_path):
    monkeypatch.delenv("FULCRUM_MODEL_CATALOG_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    catalog = load_model_catalog()

    assert {model.provider for model in catalog.models.values()} == set(Provider)
    assert set(catalog.enabled_models()) == {"mock:fast", "mock:reasoning"}
    assert catalog.get("groq:gpt-oss-20b").provider_model == "openai/gpt-oss-20b"


def test_custom_file_can_be_selected_by_environment_or_explicit_path(tmp_path, monkeypatch):
    path = tmp_path / "catalog.toml"
    path.write_text(_CUSTOM_CATALOG, encoding="utf-8")
    monkeypatch.setenv("FULCRUM_MODEL_CATALOG_PATH", str(path))
    monkeypatch.setenv("FULCRUM_GEMINI_FREE_TIER", "true")
    monkeypatch.setenv("FULCRUM_GROQ_FREE_TIER", "true")

    catalog = load_model_catalog()
    assert catalog.get("mock:example").capabilities == {Capability.STRUCTURED_OUTPUT}
    assert catalog.enabled_models() == {}

    path.write_text(_CUSTOM_CATALOG.replace("enabled = false", "enabled = true"), encoding="utf-8")
    assert set(load_model_catalog(path).enabled_models()) == {"mock:example"}
    assert catalog.enabled_models() == {}


def test_estimates_use_exact_decimal_prices_and_task_specific_fallbacks(tmp_path):
    path = tmp_path / "catalog.toml"
    path.write_text(_CUSTOM_CATALOG, encoding="utf-8")
    model = load_model_catalog(path).get("mock:example")

    assert model.input_usd_per_million_tokens == Decimal("0.15")
    assert model.estimate_token_cost(input_tokens=1000, output_tokens=500) == Decimal("0.00045")
    assert model.estimated_quality(TaskType.CODING, ComplexityLevel.HARD) == 0
    assert model.estimated_quality(TaskType.CODING, ComplexityLevel.MEDIUM) == 0.68
    assert model.estimated_quality(TaskType.SUMMARIZATION, ComplexityLevel.MEDIUM) is None
    assert model.estimated_quality(TaskType.MATH, ComplexityLevel.EASY) is None
    assert model.fits(3072, 1024)
    assert not model.fits(3073, 1024)
    assert not model.fits(100, 1025)


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ('provider = "mock"', 'provider = "unrecognized"', "provider"),
        ('provider_model = "mock-example"', 'provider_model = "   "', "provider_model"),
        ('["structured_output"]', '["imaginary"]', "capabilities"),
        ("context_window_tokens = 4096", "context_window_tokens = 0", "context_window_tokens"),
        ("max_output_tokens = 1024", "max_output_tokens = 4097", "max_output_tokens"),
        ("max_output_tokens = 1024", "max_output_tokens = true", "max_output_tokens"),
        ('"0.15"', '"-0.15"', "input_usd_per_million_tokens"),
        ('"0.15"', '"Infinity"', "input_usd_per_million_tokens"),
        ("estimated_p95_latency_ms = 250", "estimated_p95_latency_ms = -10", "estimated_p95_latency_ms"),
        ("quality.coding", "quality.unsupported", "quality.unsupported"),
        ("hard = 0.0", "hard = 1.1", "quality.coding.hard"),
        ("hard = 0.0", "hard = nan", "quality.coding.hard"),
        ("hard = 0.0", "hard = true", "quality.coding.hard"),
        ("hard = 0.0", "extreme = 0.7", "quality.coding.extreme"),
        ("mock:example", "ollama:example", "mock:name"),
        ("enabled = false", "enable = false", "enable"),
    ],
)
def test_rejects_invalid_model_config_with_a_useful_error(tmp_path, old, new, field):
    path = tmp_path / "invalid.toml"
    path.write_text(_CUSTOM_CATALOG.replace(old, new), encoding="utf-8")

    with pytest.raises(CatalogError) as caught:
        load_model_catalog(path)

    message = str(caught.value)
    assert "invalid.toml" in message
    assert "example" in message
    assert field in message


def test_rejects_duplicate_toml_entries(tmp_path):
    path = tmp_path / "duplicate.toml"
    path.write_text(_CUSTOM_CATALOG * 2, encoding="utf-8")

    with pytest.raises(CatalogError, match="duplicate.toml"):
        load_model_catalog(path)


def test_missing_custom_catalog_fails_clearly(tmp_path):
    with pytest.raises(CatalogError, match="missing.toml"):
        load_model_catalog(tmp_path / "missing.toml")


def test_evaluation_estimate_remains_distinct_from_workspace_measurements(tmp_path):
    path = tmp_path / "catalog.toml"
    path.write_text(_CUSTOM_CATALOG.replace(
        "hard = 0.0", 'hard = { value = 0.5, evaluation = "sample-v1", sample_count = 3 }',
    ), encoding="utf-8")
    catalog = load_model_catalog(path)
    model_id, task, level = "mock:example", TaskType.CODING, ComplexityLevel.HARD

    assert catalog.get(model_id).estimated_quality(task, level) == 0.5
    estimate = catalog.performance_for(model_id, task, level).quality
    assert (estimate.value, estimate.source, estimate.sample_count, estimate.evaluation) == (
        0.5, "estimate", 3, "sample-v1",
    )
    for count in (4, 5):
        observations = ModelMeasurements(quality=MeasuredValue(0.9, count))
        result = catalog.performance_for(model_id, task, level, measurements=observations).quality
        if count == 4:
            assert result == estimate
        else:
            assert (result.value, result.source, result.sample_count, result.evaluation) == (
                0.9, "measured", 5, None,
            )
    medium = catalog.performance_for(model_id, task, ComplexityLevel.MEDIUM).quality
    assert (medium.value, medium.sample_count, medium.evaluation) == (0.68, 0, None)
