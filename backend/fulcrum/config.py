from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FULCRUM_",
        env_file=".env",
        extra="ignore",
    )

    database_url: str = "sqlite:///./fulcrum.db"
