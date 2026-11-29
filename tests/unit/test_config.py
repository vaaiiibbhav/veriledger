import pytest

from veriledger.config import ConfigError, load_settings

VAR = "VERILEDGER_DATABASE_URL"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_or_blank_database_url_fails_fast(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(VAR, raising=False)
    else:
        monkeypatch.setenv(VAR, value)
    with pytest.raises(ConfigError, match=VAR):
        load_settings()


def test_malformed_database_url_fails_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(VAR, "not a url s3cret-pw")
    with pytest.raises(ConfigError, match=VAR) as exc_info:
        load_settings()
    assert "s3cret-pw" not in str(exc_info.value)


def test_a_missing_redis_url_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(VAR, "postgresql+psycopg://app:pw@127.0.0.1:5432/veriledger")
    monkeypatch.delenv("VERILEDGER_REDIS_URL", raising=False)
    with pytest.raises(ConfigError, match="VERILEDGER_REDIS_URL"):
        load_settings()


def test_password_never_appears_in_repr_or_str(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(VAR, "postgresql+psycopg://app:s3cret-pw@127.0.0.1:5432/veriledger")
    monkeypatch.setenv("VERILEDGER_REDIS_URL", "redis://:r3dis-pw@127.0.0.1:6379/0")
    settings = load_settings()
    for secret in ("s3cret-pw", "r3dis-pw"):
        assert secret not in repr(settings)
        assert secret not in str(settings)
