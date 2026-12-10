from pathlib import Path

from dotenv import dotenv_values
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import load_model_catalog


ROOT = Path(__file__).resolve().parents[2]


def test_railway_profile_contains_only_the_expected_free_providers(monkeypatch):
    profile = ROOT / "deploy/railway.defaults.env"
    for name in dotenv_values(profile):
        monkeypatch.delenv(name, raising=False)
    config = Settings(
        _env_file=profile, model_catalog_path=None,
        database_url="postgresql+psycopg://fulcrum@postgres/fulcrum", redis_url="redis://redis:6379",
    )
    catalog = load_model_catalog(settings=config)
    active = {key: m for key, m in catalog.enabled_models().items() if m.provider in config.routing_available_providers}
    assert config.free_models_only and config.deployment_hardened and config.session_secure_cookie
    assert len(active) == 13 and all(model.estimate_token_cost(1, 1) == 0 for model in active.values())
    assert {name for name, quota in config.provider_quotas.items() if quota.requests_per_day is not None} == {
        "gemini:hydrogen", "gemini:3.8-flash", "gemini:3.6-flash", "gemini:3.5-flash-lite",
        "gemini:flash-lite", "gemini:gemma-4-26b", "groq:gpt-oss-20b", "groq:gpt-oss-120b",
        "groq:qwen3.8-27b", "openrouter",
    }
    assert config.provider_quotas["gemini:hydrogen"].requests_per_day == 20
    assert config.provider_quotas["openrouter"].requests_per_day == 50


def test_free_mode_refuses_paid_providers_or_overriding_the_catalog():
    for overrides in ({"routing_available_providers": ["openai"]},
                      {"routing_available_providers": ["groq"], "groq_free_tier": False},
                      {"model_catalog_path": Path("custom.toml")}):
        args = {"routing_available_providers": ["groq"], "groq_free_tier": True, **overrides}
        with pytest.raises(ValidationError, match="Free-only"):
            Settings(_env_file=None, free_models_only=True, **args)


def test_dashboard_assets_and_production_headers(tmp_path):
    (tmp_path / "index.html").write_text("<title>Fulcrum</title>")
    (tmp_path / "theme.js").write_text("const theme = 'dark';")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "main.js").write_text("export {}")
    settings = Settings(_env_file=None, dashboard_dist_dir=tmp_path,
                        database_url=f"sqlite:///{tmp_path / 'test.db'}")
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        client.app.state.deployment_hardened = True
        response = client.get("/")
        assert response.is_success and "Fulcrum" in response.text
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["strict-transport-security"] == "max-age=31536000"
        assert client.get("/assets/main.js").headers["cache-control"].endswith("immutable")
        assert client.get("/theme.js").is_success
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/metrics").status_code == 404
        assert client.post("/auth/login", content=b"x" * (2 * 1024 * 1024 + 1)).status_code == 413
