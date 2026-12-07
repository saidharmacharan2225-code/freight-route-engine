from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FRE_", env_file=".env", extra="ignore")

    environment: str = "local"
    log_level: str = "INFO"

    gateway_hub: str = Field(default="LEJ", min_length=3, max_length=3)
    planning_horizon_minutes: int = Field(default=72 * 60, gt=0)
    solver_time_limit_seconds: float = Field(default=4.0, gt=0)
    solver_penalty_tiers: int = Field(default=4, ge=1, le=8)
    sla_risk_threshold: float = Field(
        default=0.15,
        ge=0.0,
        le=1.0,
        description="Fraction of affected express revenue at risk that triggers a re-solve.",
    )

    openweather_api_key: SecretStr | None = None
    openweather_base_url: str = "https://api.openweathermap.org/data/2.5"
    weather_cache_ttl_seconds: int = Field(default=600, gt=0)
    weather_timeout_seconds: float = Field(default=3.0, gt=0)

    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-opus-5-5"
    brief_timeout_seconds: float = Field(default=20.0, gt=0)

    redis_url: str | None = None
    database_url: str | None = None

    telemetry_tick_seconds: float = Field(default=5.0, gt=0)
    frontend_dir: str | None = Field(
        default=None, description="Serve the operator console from this directory when set."
    )
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:8080"])


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
