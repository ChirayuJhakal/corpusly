from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    debug: bool
    log_level: str = "INFO"
    database_url: str
    jwt_secret: str
    access_token_ttl_minutes: int = 15
    redis_url: str
    celery_broker_url: str
    celery_visibility_timeout_seconds: int = 300
    ingest_lease_seconds: int = 60
    sweep_pending_after_seconds: int = 300
    sweep_interval_seconds: int = 60
    sweep_batch_size: int = 100
    pending_stuck_after_seconds: int = 600
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
