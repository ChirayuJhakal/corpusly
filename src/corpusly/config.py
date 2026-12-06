from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    debug: bool
    database_url: str
    max_retry_attempts: int = 5
    retry_base_delay_ms: float = 10
    retry_max_delay_ms: float = 200
    model_config = SettingsConfigDict(env_file=".env")

settings = Settings()
