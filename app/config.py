"""Application settings, read from environment variables (or a .env file)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://shop:shop@localhost:5432/shop"

    # WhatsApp Business (Cloud API). Leave WHATSAPP_MODE=mock to run without Meta credentials.
    whatsapp_mode: str = "mock"  # "mock" or "live"
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = "dev-verify-token"
    whatsapp_app_secret: str = ""  # used to check X-Hub-Signature-256 on webhooks
    whatsapp_api_version: str = "v21.0"

    # Staff member who approves refunds / address changes (receives Approve/Reject buttons).
    staff_whatsapp_number: str = "15550009999"
    public_base_url: str = "http://localhost:8000"
    approval_link_secret: str = "change-me"

    # Language understanding. "rules" needs no API key; "claude" uses the Anthropic API.
    nlu_mode: str = "rules"
    anthropic_model: str = "claude-opus-5-5"

    # Langfuse tracing is turned on automatically when these are set.
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"

    shop_name: str = "Corner Home Store"


@lru_cache
def get_settings() -> Settings:
    return Settings()
