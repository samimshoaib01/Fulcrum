from pathlib import Path

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FULCRUM_",
        env_file=".env",
        extra="ignore",
    )

    database_url: str = "sqlite:///./fulcrum.db"
    model_catalog_path: Path | None = None
    ollama_endpoint: AnyHttpUrl = AnyHttpUrl("http://127.0.0.1:11434")
    ollama_model: str = ""
    ollama_timeout_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    ollama_api_key: SecretStr | None = None

    @field_validator("ollama_endpoint")
    @classmethod
    def validate_ollama_endpoint(cls, endpoint: AnyHttpUrl) -> AnyHttpUrl:
        if any(
            value is not None
            for value in (endpoint.query, endpoint.fragment, endpoint.username, endpoint.password)
        ):
            raise ValueError("Use an Ollama base URL and configure authentication separately.")
        return endpoint
