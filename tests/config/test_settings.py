import pytest
from pydantic import SecretStr, ValidationError

from app.config.settings import Settings


def test_api_key_settings_are_redacted_secrets():
    secrets = ("fmp-secret", "openai-secret", "gemini-secret")

    settings = Settings(
        fmp_api_key=secrets[0],
        openai_api_key=secrets[1],
        gemini_api_key=secrets[2],
    )

    api_keys = (
        settings.fmp_api_key,
        settings.openai_api_key,
        settings.gemini_api_key,
    )
    assert all(isinstance(api_key, SecretStr) for api_key in api_keys)
    assert tuple(api_key.get_secret_value() for api_key in api_keys) == secrets
    assert all(secret not in repr(settings) for secret in secrets)


def test_settings_reject_unsupported_provider():
    with pytest.raises(ValidationError, match="Input should be 'FMP'"):
        Settings(provider_identity="UNSUPPORTED")


@pytest.mark.parametrize(
    "variable",
    ["SECRET_KEY", "STORAGE_KEY", "STORAGE_SECRET", "LITELLM_MASTER_KEY"],
)
def test_settings_refuse_to_load_without_a_runtime_secret(monkeypatch, variable):
    monkeypatch.delenv(variable)

    with pytest.raises(ValidationError, match=f"(?i){variable}\n  Field required"):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    ("secret_key", "reason"),
    [
        ("TEST", "published placeholder"),
        ("replace-with-a-long-random-jwt-signing-key", "published placeholder"),
        ("31-bytes-is-one-short-for-hs256", "at least 32 bytes"),
    ],
)
def test_settings_reject_an_insecure_secret_key(monkeypatch, secret_key, reason):
    monkeypatch.setenv("SECRET_KEY", secret_key)

    with pytest.raises(ValidationError, match=reason):
        Settings(_env_file=None)
