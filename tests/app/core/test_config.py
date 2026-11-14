import pytest

from app.core.config import ConfigError, load_config

_TOKEN = "FAKE_SECRET_FOR_TESTS"


@pytest.mark.parametrize(
    ("ids", "expected"),
    [("123", (123,)), (" 123 , 456 , 789 ", (123, 456, 789))],
)
def test_load_config(ids: str, expected: tuple[int, ...]) -> None:
    config = load_config(
        {"TELEGRAM_BOT_TOKEN": _TOKEN, "ALLOWED_TELEGRAM_USER_IDS": ids}
    )
    assert config.telegram_bot_token == _TOKEN
    assert config.allowed_telegram_user_ids == expected
    assert _TOKEN not in repr(config)
    assert _TOKEN not in str(config)


@pytest.mark.parametrize("token", [None, "   "])
def test_load_config_rejects_missing_token(token: str | None) -> None:
    env = {"ALLOWED_TELEGRAM_USER_IDS": "123"}
    if token is not None:
        env["TELEGRAM_BOT_TOKEN"] = token
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        load_config(env)


@pytest.mark.parametrize("ids", [None, "1,2,1", "x", "0", "1,"])
def test_load_config_rejects_invalid_ids(ids: str | None) -> None:
    env = {"TELEGRAM_BOT_TOKEN": _TOKEN}
    if ids is not None:
        env["ALLOWED_TELEGRAM_USER_IDS"] = ids
    with pytest.raises(ConfigError, match="ALLOWED_TELEGRAM_USER_IDS") as error:
        load_config(env)
    assert _TOKEN not in str(error.value)


def test_load_config_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "123")
    assert load_config().allowed_telegram_user_ids == (123,)
