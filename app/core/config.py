from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict

from app.core.budget import BASE_DIR, ContextBudget


class Settings(ContextBudget):
    llm_api_key: SecretStr
    llm_base_url: str
    llm_model: str

    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="forbid")


settings = Settings()
