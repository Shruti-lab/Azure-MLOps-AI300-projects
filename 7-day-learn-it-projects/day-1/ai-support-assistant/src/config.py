from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "AI Support Assistant"
    environment: Literal["dev", "production"] = "dev"
    admin_email: str

    # dev (Groq chat + local embeddings)
    groq_api_key: SecretStr | None = None
    groq_chat_model: str | None = "openai/gpt-oss-120b"
    groq_audio_model: str | None = "whisper-large-v3-turbo"
    llm_judge_model: str | None = "openai/gpt-oss-120b"
    local_embedding_model: str = "BAAI/bge-small-en-v1.5"

    # production (Azure)
    azure_openai_endpoint: str | None = None
    azure_openai_api_key: SecretStr | None = None
    azure_openai_api_version: str | None = None
    azure_openai_chat_deployment: str | None = None
    azure_openai_embedding_deployment: str | None = None
    azure_search_endpoint: str | None = None
    azure_search_api_key: SecretStr | None = None
    azure_search_index_name: str = "support-chunks"

    # shared
    docs_dir: str = "docs"
    prompts_dir: str = "prompts"
    vector_store_dir: str = "vector_store"
    chunk_size: int = 1000
    chunk_overlap: int = 150
    top_k: int = 4
    relevance_threshold: float = 0.6

    # extra="ignore": .env also holds keys read by other tools (e.g. CONFIDENT_API_KEY
    # for DeepEval), which are not app settings.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @model_validator(mode="after")
    def _require_env_settings(self) -> "Settings":
        # azure_search_api_key is optional: when empty, the app uses managed identity
        # (DefaultAzureCredential) for Azure AI Search once deployed on Azure.
        required = (
            [
                "azure_openai_endpoint",
                "azure_openai_api_key",
                "azure_openai_api_version",
                "azure_openai_chat_deployment",
                "azure_openai_embedding_deployment",
                "azure_search_endpoint",
            ]
            if self.is_production
            else ["groq_api_key", "groq_chat_model"]
        )
        missing = []
        for field in required:
            value = getattr(self, field)
            if isinstance(value, SecretStr):
                value = value.get_secret_value()
            if not value:
                missing.append(field)
        if (
            missing
        ):  # only raise after checking ALL fields; never expose values, names only
            raise ValueError(
                f"Missing settings for '{self.environment}': {', '.join(missing)}"
            )
        return self


settings = Settings()
