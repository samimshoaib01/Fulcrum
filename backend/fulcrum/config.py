from pathlib import Path
from typing import Annotated

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url


QuotaAmount = Annotated[int, Field(ge=1, le=1_000_000_000)]


class ProviderQuota(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_inflight: Annotated[int, Field(ge=1, le=10000)] | None = None
    requests_per_day: QuotaAmount | None = None
    requests_per_minute: QuotaAmount | None = None
    tokens_per_minute: QuotaAmount | None = None
    request_burst: QuotaAmount | None = None
    token_burst: QuotaAmount | None = None
    conservative_token_refill: bool = False

    @model_validator(mode="after")
    def validate_bursts(self):
        if self.request_burst is not None and self.requests_per_minute is None:
            raise ValueError("request_burst requires requests_per_minute")
        if self.token_burst is not None and self.tokens_per_minute is None:
            raise ValueError("token_burst requires tokens_per_minute")
        if self.conservative_token_refill and (
            self.token_burst is None or self.tokens_per_minute is None or self.token_burst >= self.tokens_per_minute
        ):
            raise ValueError("The token burst must be below the token limit for conservative refill")
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FULCRUM_",
        env_file=".env",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    database_url: str = Field(default="sqlite:///./fulcrum.db", repr=False)
    database_password: SecretStr | None = None
    session_secure_cookie: bool = True
    redis_url: SecretStr | None = None
    otel_enabled: bool = False
    deployment_hardened: bool = False
    demo_enabled: bool = False
    dashboard_dist_dir: Path | None = None
    free_models_only: bool = False
    rate_limit_namespace: str = Field(default="fulcrum:quota", pattern=r"^[a-zA-Z0-9:_-]{1,100}$")
    workspace_requests_per_minute: int = Field(default=120, ge=1, le=1_000_000_000)
    caller_requests_per_minute: int = Field(default=30, ge=1, le=1_000_000_000)
    workspace_dashboard_requests_per_minute: QuotaAmount = 120
    caller_dashboard_requests_per_minute: QuotaAmount = 60
    workspace_dashboard_request_burst: QuotaAmount = 40
    caller_dashboard_request_burst: QuotaAmount = 20
    workspace_tokens_per_minute: int = Field(default=120_000, ge=1, le=1_000_000_000)
    login_attempts_per_minute: int = Field(default=10, ge=1, le=1_000_000)
    total_login_attempts_per_minute: int = Field(default=120, ge=1, le=1_000_000)
    caller_tokens_per_minute: int = Field(default=30_000, ge=1, le=1_000_000_000)
    workspace_request_burst: QuotaAmount | None = None
    caller_request_burst: QuotaAmount | None = None
    workspace_token_burst: QuotaAmount | None = None
    caller_token_burst: QuotaAmount | None = None
    generation_max_inflight: int = Field(default=64, ge=1, le=10000)
    provider_max_inflight: int = Field(default=32, ge=1, le=10000)
    provider_quotas: dict[str, ProviderQuota] = Field(default_factory=dict)
    model_catalog_path: Path | None = None
    routing_available_providers: frozenset[str] = frozenset({"mock"})
    routing_exploration_rate: float = Field(default=0.05, ge=0, le=1, allow_inf_nan=False)
    generation_timeout_seconds: float = Field(default=30.0, gt=0, le=3600, allow_inf_nan=False)
    generation_attempt_timeout_seconds: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    generation_max_retries: int = Field(default=1, ge=0, le=5)
    generation_initial_backoff_seconds: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    generation_max_backoff_seconds: float = Field(default=2.0, ge=0, allow_inf_nan=False)
    provider_circuit_failure_threshold: int = Field(default=3, gt=0)
    provider_circuit_cooldown_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    gemini_free_tier: bool = False
    groq_api_key: SecretStr | None = None
    groq_free_tier: bool = False
    openrouter_api_key: SecretStr | None = None
    openrouter_free_tier: bool = False
    deepseek_api_key: SecretStr | None = None
    together_api_key: SecretStr | None = None
    ollama_endpoint: AnyHttpUrl = AnyHttpUrl("http://127.0.0.1:11434")
    ollama_model: str = ""
    ollama_timeout_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    ollama_api_key: SecretStr | None = None

    @model_validator(mode="after")
    def configure_database_password(self):
        if self.provider_quotas and self.redis_url is None:
            raise ValueError("Provider quotas require Redis")
        if any(":" in scope and quota.max_inflight is not None for scope, quota in self.provider_quotas.items()):
            raise ValueError("max_inflight belongs to a provider quota scope")
        if self.free_models_only and (
            self.model_catalog_path is not None
            or not self.routing_available_providers
            or not self.routing_available_providers <= {"gemini", "groq", "openrouter"}
            or "gemini" in self.routing_available_providers and not self.gemini_free_tier
            or "groq" in self.routing_available_providers and not self.groq_free_tier
            or "openrouter" in self.routing_available_providers and not self.openrouter_free_tier
        ):
            raise ValueError("Free-only deployments require the bundled Gemini, Groq, and OpenRouter free presets")
        if self.demo_enabled and (
            self.redis_url is None or not (
                self.free_models_only or (
                    not self.deployment_hardened and self.routing_available_providers == {"mock"}
                    and self.model_catalog_path is None
                )
            )
        ):
            raise ValueError("The public demo requires Redis and a free-only or local mock model catalog")
        if self.deployment_hardened and (
            not self.session_secure_cookie or self.redis_url is None
            or make_url(self.database_url).get_backend_name() != "postgresql"
        ):
            raise ValueError("Hardened deployment requires secure cookies, PostgreSQL, and Redis")
        if self.database_password is not None:
            self.database_url = make_url(self.database_url).set(
                password=self.database_password.get_secret_value(),
            ).render_as_string(hide_password=False)
        return self

    @field_validator("ollama_endpoint")
    @classmethod
    def validate_ollama_endpoint(cls, endpoint: AnyHttpUrl) -> AnyHttpUrl:
        if any(
            value is not None
            for value in (endpoint.query, endpoint.fragment, endpoint.username, endpoint.password)
        ):
            raise ValueError("Use an Ollama base URL and configure authentication separately.")
        return endpoint
