from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    debug: bool
    database_url: str
    jwt_secret: str
    access_token_ttl_minutes: int = 15
    redis_url: str
    celery_broker_url: str
    celery_visibility_timeout_seconds: int = 300
    ingest_lease_seconds: int = 60
    model_config = SettingsConfigDict(env_file=".env")

settings = Settings()
