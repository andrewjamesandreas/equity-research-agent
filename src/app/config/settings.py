from pathlib import Path
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.financial_payloads import ProviderIdentity

PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Placeholders published in this repository's examples or former defaults.
_PLACEHOLDER_SECRET_KEYS = frozenset(
    {
        "TEST",
        "replace-with-a-long-random-secret",
        "replace-with-a-long-random-jwt-signing-key",
    }
)
# RFC 7518 requires an HS256 key at least as long as the 256-bit hash output.
_MIN_SECRET_KEY_BYTES = 32
_GENERATE_SECRET_KEY_HINT = (
    'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
)


class Settings(BaseSettings):
    """
    Centralized application settings using Pydantic Settings v2.
    Validates environment variables at startup.
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Database: defaults match the local Compose credentials and .env.example.
    database_url: str = (
        "postgresql+psycopg://postgres:postgres@localhost:5432/investment_db"
    )

    # Storage (RustFS / S3)
    storage_bucket: str = "investment-agent"
    storage_key: str
    storage_secret: SecretStr
    storage_endpoint: str = "http://localhost:9000"
    storage_use_ssl: bool = False

    # External APIs
    fmp_api_key: SecretStr = SecretStr("TEST")
    openai_api_key: SecretStr = SecretStr("TEST")
    gemini_api_key: SecretStr = SecretStr("TEST")
    # SEC EDGAR fair-access contact, e.g. "Investment Agent ops@example.com".
    sec_user_agent: str | None = None

    # Broker (Redis)
    broker_url: str = "redis://localhost:6379/0"
    task_timeout: int = 120  # Default 2 minutes for agent analysis

    # External data provider
    provider_identity: ProviderIdentity = ProviderIdentity.FMP

    # litellm
    litellm_database_url: str = "postgresql://postgres:postgres@litellm_db:5432/litellm"
    litellm_base_url: str = "http://localhost:4000"
    litellm_master_key: SecretStr

    # Shared allocation for Question Assessment calls across every worker/route.
    question_provider_capacity_redis_url: str | None = None  # Falls back to broker_url.
    question_provider_capacity_policy_id: str = "sec-question-provider/v1"
    question_provider_capacity_scope: str = "sec-question-provider"
    question_provider_requests_per_minute: int = Field(default=60, gt=0)
    question_provider_tokens_per_minute: int = Field(default=120_000, gt=0)

    # FastAPI Authentication
    SECRET_KEY: SecretStr
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    browser_origin: str | None = None
    public_registration_enabled: bool = False

    # Admission limits apply to new trial submissions, never saved snapshots.
    trial_max_questions: int = Field(default=104, gt=0)
    trial_max_filings_per_form: int = Field(default=3, gt=0)
    trial_max_question_characters: int = Field(default=4000, gt=0)
    trial_max_query_characters: int = Field(default=4000, gt=0)
    trial_max_configuration_bytes: int = Field(default=1_048_576, gt=0, le=4_194_304)

    @field_validator("litellm_master_key")
    @classmethod
    def validate_litellm_master_key(cls, value: SecretStr):
        if not value.get_secret_value().startswith("sk-"):
            raise ValueError("LITELLM_MASTER_KEY must start with sk-")
        return value

    @field_validator("SECRET_KEY")
    @classmethod
    def validate_secret_key(cls, value: SecretStr) -> SecretStr:
        key = value.get_secret_value()
        if key in _PLACEHOLDER_SECRET_KEYS:
            raise ValueError(
                f"SECRET_KEY is a published placeholder. {_GENERATE_SECRET_KEY_HINT}"
            )
        if len(key.encode()) < _MIN_SECRET_KEY_BYTES:
            raise ValueError(
                f"SECRET_KEY must be at least {_MIN_SECRET_KEY_BYTES} bytes. "
                f"{_GENERATE_SECRET_KEY_HINT}"
            )
        return value


settings = Settings()
