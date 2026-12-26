import secrets

from pydantic import Field, PrivateAttr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# .env.example ships values starting with this, and the repo is public.
PLACEHOLDER_PREFIX = "changeme"
# "demo" is demo/docker-compose.yml, whose passwords are public too.
RELAXED_ENVIRONMENTS = ("development", "testing", "demo")
MIN_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    """Environment-driven configuration. DB credentials are split into
    individual fields so each can be rotated independently in a secrets manager."""

    # Database
    postgres_user: str = "netwatch"
    postgres_password: str = "changeme"
    postgres_db: str = "netwatch"
    postgres_host: str = "db"
    postgres_port: int = 5432

    # API server
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    log_level: str = "info"

    # Runtime context
    environment: str = "development"

    # Comma-separated allowed origins; "*" is dev-only.
    cors_origins: str = "*"

    # Writes per key per minute. In-memory limiter: per-process until Redis (P6).
    rate_limit_per_minute: int = 120

    # Metrics older than this are purged opportunistically; 0 disables.
    metric_retention_days: int = 30

    # Source of truth. Empty token disables SoT sync (503 from /v1/sot/sync).
    nautobot_url: str = "http://nautobot:8080"
    nautobot_token: str = ""
    # Shared secret for verifying Nautobot webhook signatures; empty disables.
    nautobot_webhook_secret: str = ""

    # Job queue broker. DB 2: Nautobot's cache and celery use 0 and 1.
    redis_url: str = "redis://redis:6379/2"

    # Human auth. Rotating jwt_secret invalidates every issued token.
    jwt_secret: str = ""
    jwt_expire_minutes: int = 60
    _jwt_secret_is_temporary: bool = PrivateAttr(default=False)

    # Failed logins per minute from one address: against one username, and in total.
    login_failures_per_user: int = Field(default=5, ge=1)
    login_failures_per_address: int = Field(default=30, ge=1)

    # Config snapshot sweep; also the drift check, so this is detection latency.
    backup_interval_hours: int = 6

    # Config change counts as authorized if a change on that device ran this recently.
    drift_correlation_minutes: int = 60

    # A device undoes a change unless we reconnect and confirm within this window.
    # Whole minutes: IOS and Junos accept nothing finer.
    change_revert_minutes: int = Field(default=2, ge=1, le=120)

    # Longest a job may run, and longest it may wait. A change that waited longer
    # is released, not run late: nobody expects it to land after its window.
    job_timeout_minutes: int = Field(default=60, ge=1)
    job_queue_expiry_minutes: int = Field(default=15, ge=1)

    # Device credentials for job executors (same pair the poller uses).
    netmiko_username: str = ""
    netmiko_password: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def jwt_secret_is_temporary(self) -> bool:
        return self._jwt_secret_is_temporary

    @model_validator(mode="after")
    def _refuse_published_secrets(self) -> "Settings":
        """Outside dev/testing, refuse to start on a secret anyone can read on GitHub (FM-C2)."""
        jwt_secret_unset = not self.jwt_secret or self.jwt_secret.startswith(PLACEHOLDER_PREFIX)
        if self.environment in RELAXED_ENVIRONMENTS:
            if jwt_secret_unset:
                self.jwt_secret = secrets.token_hex(32)
                self._jwt_secret_is_temporary = True
            return self

        problems = [
            f"{name.upper()} is still a placeholder"
            for name in ("postgres_password", "nautobot_token", "nautobot_webhook_secret")
            if getattr(self, name).startswith(PLACEHOLDER_PREFIX)
        ]
        if jwt_secret_unset:
            problems.append("JWT_SECRET is not set")
        elif len(self.jwt_secret) < MIN_JWT_SECRET_LENGTH:
            problems.append(f"JWT_SECRET is shorter than {MIN_JWT_SECRET_LENGTH} characters")
        if problems:
            raise ValueError(
                f"Refusing to start with ENVIRONMENT={self.environment!r}: {'; '.join(problems)}"
            )
        return self

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # Real env vars take priority over .env values.
    # Hidden input: a refusal to start would otherwise print every secret to the log.
    model_config = SettingsConfigDict(
        env_file=".env", case_sensitive=False, hide_input_in_errors=True
    )


settings = Settings()
