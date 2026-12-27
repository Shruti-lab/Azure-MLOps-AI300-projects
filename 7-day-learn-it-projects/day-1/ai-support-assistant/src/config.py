import re
from typing import Literal

from pydantic import Field, SecretStr, model_validator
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
    # Blob Storage keeps the original uploads (AZURE_ARCHITECTURE.md). Access uses
    # DefaultAzureCredential: managed identity on Azure, `az login` locally.
    azure_storage_account_url: str | None = None
    azure_storage_container: str = "documents"
    # Cosmos DB (NoSQL) holds one metadata item per document, partitioned by /owner.
    # The key is optional: when empty, managed identity is used (see AZURE_STEPS.md).
    azure_cosmos_endpoint: str | None = None
    azure_cosmos_key: SecretStr | None = None
    azure_cosmos_database: str = "support"
    azure_cosmos_container: str = "documents"

    # shared
    docs_dir: str = "docs"
    prompts_dir: str = "prompts"
    vector_store_dir: str = "vector_store"
    chunk_size: int = 1000
    chunk_overlap: int = 150
    top_k: int = 4
    relevance_threshold: float = 0.6

    # access control and limits
    # Production only (dev has no users, no auth and no limits).
    # The chat bot proves itself with access_code in the X-Access-Code header and
    # names the user in X-User-Id. Event Grid proves itself with event_secret
    # (a separate value: it can trigger indexing but cannot act as a user).
    access_code: SecretStr | None = Field(default=None, min_length=16)
    event_secret: SecretStr | None = Field(default=None, min_length=16)
    # Telegram bot (production only, webhook only: there is no polling mode).
    # The bot is switched on by setting the token. Telegram proves a request really
    # comes from it with the secret it was given in setWebhook.
    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    # Telegram user ids allowed to use the bot, e.g. "123456789,987654321".
    # "*" means everyone (every message still costs model calls: keep the rate limits).
    telegram_allowed_user_ids: str = ""
    max_upload_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    max_pdf_pages: int = Field(default=200, gt=0)
    rate_limit_per_minute: int = Field(default=60, ge=0)  # 0 = off
    upload_limit_per_hour: int = Field(default=10, ge=0)  # 0 = off

    # extra="ignore": .env also holds keys read by other tools (e.g. CONFIDENT_API_KEY
    # for DeepEval), which are not app settings.
    # hide_input_in_errors: a validation error must never print the rejected value;
    # it may be a secret (e.g. a too-short ACCESS_CODE).
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def telegram_enabled(self) -> bool:
        token = self.telegram_bot_token
        return self.is_production and bool(token and token.get_secret_value())

    @property
    def telegram_allowed_ids(self) -> set[str]:
        return {
            p.strip() for p in self.telegram_allowed_user_ids.split(",") if p.strip()
        }

    @model_validator(mode="after")
    def _validate_telegram(self) -> "Settings":
        if not (self.telegram_bot_token and self.telegram_bot_token.get_secret_value()):
            return self  # bot not configured: nothing to check
        secret = (
            self.telegram_webhook_secret.get_secret_value()
            if self.telegram_webhook_secret
            else ""
        )
        # names only in the messages: never echo a value that may be a secret
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", secret):
            raise ValueError(
                "TELEGRAM_WEBHOOK_SECRET is required with TELEGRAM_BOT_TOKEN: "
                "16-256 characters, only letters, digits, '_' and '-'"
            )
        ids = self.telegram_allowed_ids
        if not ids or not all(i == "*" or i.isdigit() for i in ids):
            raise ValueError(
                "TELEGRAM_ALLOWED_USER_IDS must list numeric Telegram user ids "
                "separated by commas, or * for everyone"
            )
        return self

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
                "azure_storage_account_url",
                "azure_cosmos_endpoint",
                "access_code",
                "event_secret",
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
