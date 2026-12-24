"""Typed settings. Everything comes from environment variables; see .env.example."""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,  # startup errors are logged and must not show secrets
    )

    environment: Literal["development", "production"] = "production"
    log_level: str = "INFO"
    public_url: str = "http://localhost:3000"

    database_url: str = "postgresql+psycopg://reviewer:reviewer@localhost:5432/reviewer"
    redis_url: str = "redis://localhost:6379/0"

    # --- Auth ---------------------------------------------------------------
    session_secret: SecretStr = SecretStr("")
    session_max_age_seconds: int = 8 * 3600
    demo_login_enabled: bool = False
    metrics_token: SecretStr | None = None

    # --- GitHub -------------------------------------------------------------
    # "fixture" points the same adapter at the local fake GitHub server.
    github_mode: Literal["github", "fixture"] = "github"
    github_api_url: str = "https://api.github.com"
    github_web_url: str = "https://github.com"
    github_app_id: str = ""
    github_app_slug: str = ""
    github_client_id: str = ""
    github_client_secret: SecretStr = SecretStr("")
    github_private_key: SecretStr = SecretStr("")
    github_webhook_secret: SecretStr = SecretStr("")
    github_timeout_seconds: float = 20.0
    webhook_max_bytes: int = 25 * 1024 * 1024  # GitHub caps payloads at 25 MB

    # --- LLM ----------------------------------------------------------------
    llm_provider: Literal["mock", "anthropic"] = "mock"
    anthropic_api_key: SecretStr = SecretStr("")
    llm_model: str = "claude-opus-5-6"
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_max_output_tokens: int = Field(16_000, ge=1_000, le=20_000)
    llm_timeout_seconds: float = 240.0
    llm_invalid_output_retries: int = Field(1, ge=0, le=3)

    # --- Analysis bounds ----------------------------------------------------
    max_files: int = 40
    max_file_bytes: int = 200_000
    max_function_chars: int = 16_000
    max_context_chars_per_file: int = 24_000
    max_related_files: int = 12
    # Project guidance, dependencies and layout sent with every model call. 0 sends none.
    max_project_context_chars: int = Field(10_000, ge=0)
    max_batch_chars: int = 80_000
    max_batches: int = 5
    max_findings_per_run: int = 20

    # --- Consumption, per repository, rolling 24 hours ----------------------
    max_runs_per_repo_per_day: int = 100
    max_tokens_per_repo_per_day: int = 2_000_000

    # --- Jobs ---------------------------------------------------------------
    # Keeps one busy account from taking every worker. 0 means no limit.
    max_parallel_runs_per_installation: int = Field(4, ge=0)
    parallel_wait_seconds: float = Field(10.0, gt=0)
    job_soft_time_limit: int = 840
    job_hard_time_limit: int = 900
    lease_grace_seconds: int = 60
    max_attempts: int = 4
    retry_base_seconds: float = 5.0
    retry_max_seconds: float = 600.0
    dispatch_interval_seconds: float = 1.0
    recovery_interval_seconds: float = 15.0
    lost_job_after_seconds: int = 1800

    # --- Data retention -----------------------------------------------------
    retention_days: int = Field(90, ge=0)  # 0 keeps everything
    purge_interval_seconds: float = 3600.0

    @property
    def is_fixture(self) -> bool:
        return self.github_mode == "fixture"

    @property
    def lease_seconds(self) -> int:
        """A lease must outlive the hard kill, or two workers could own one run."""
        return self.job_hard_time_limit + self.lease_grace_seconds

    @model_validator(mode="after")
    def _refuse_unsafe_combinations(self) -> Self:
        problems: list[str] = []
        if self.demo_login_enabled and self.environment != "development":
            problems.append("DEMO_LOGIN_ENABLED requires ENVIRONMENT=development")
        if self.is_fixture and self.environment != "development":
            problems.append("GITHUB_MODE=fixture requires ENVIRONMENT=development")
        if self.demo_login_enabled and not self.is_fixture:
            problems.append("DEMO_LOGIN_ENABLED requires GITHUB_MODE=fixture")
        if len(self.session_secret.get_secret_value()) < 32:
            problems.append("SESSION_SECRET must be at least 32 characters")
        if len(self.github_webhook_secret.get_secret_value()) < 16:
            problems.append("GITHUB_WEBHOOK_SECRET must be at least 16 characters")
        if not self.is_fixture:
            for name in ("github_app_id", "github_app_slug", "github_client_id"):
                if not getattr(self, name):
                    problems.append(f"{name.upper()} is required when GITHUB_MODE=github")
            for name in ("github_client_secret", "github_private_key"):
                if not getattr(self, name).get_secret_value():
                    problems.append(f"{name.upper()} is required when GITHUB_MODE=github")
        if self.environment == "production":
            if not self.public_url.startswith("https://"):
                problems.append("PUBLIC_URL must be https in production")
            if self.metrics_token is None:
                problems.append("METRICS_TOKEN is required in production")
        if self.llm_provider == "anthropic" and not self.anthropic_api_key.get_secret_value():
            problems.append("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        if 0 < self.retention_days < 7:
            # GitHub can redeliver events for days; their delivery IDs must still be known.
            problems.append("RETENTION_DAYS must be 0 (keep everything) or at least 7")
        if self.job_soft_time_limit >= self.job_hard_time_limit:
            problems.append("JOB_SOFT_TIME_LIMIT must be below JOB_HARD_TIME_LIMIT")
        if problems:
            raise ValueError("; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
