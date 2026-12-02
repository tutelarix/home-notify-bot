from pathlib import Path

import pytest

from app.core.config import CloudflareTurnConfig, ConfigError, YasnoConfig, load_config

_TOKEN = "FAKE_SECRET_FOR_TESTS"


@pytest.mark.parametrize(
    ("ids", "expected"),
    [("123", (123,)), (" 123 , 456 , 789 ", (123, 456, 789))],
)
def test_load_config(ids: str, expected: tuple[int, ...], tmp_path: Path) -> None:
    config = load_config(
        {
            "TELEGRAM_BOT_TOKEN": _TOKEN,
            "ALLOWED_TELEGRAM_USER_IDS": ids,
            "YASNO_STREET": "Fictional Street",
            "YASNO_HOUSE": "7",
            "NOTIFICATION_HISTORY_PATH": str(tmp_path / "history.sqlite"),
        }
    )
    assert config.telegram_bot_token == _TOKEN
    assert config.allowed_telegram_user_ids == expected
    assert config.deye is None
    assert config.time_zone.key == "Europe/Kyiv"
    assert config.yasno == YasnoConfig(
        "Fictional Street", "7", tmp_path / "history.sqlite"
    )
    assert _TOKEN not in repr(config)
    assert _TOKEN not in str(config)


def test_time_zone_accepts_an_iana_zone_and_rejects_an_unknown_zone() -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": _TOKEN,
        "ALLOWED_TELEGRAM_USER_IDS": "123",
        "TIME_ZONE": " America/Toronto ",
    }
    assert load_config(env).time_zone.key == "America/Toronto"
    unknown = "Invalid/Fictional_Zone"
    with pytest.raises(ConfigError, match="TIME_ZONE") as error:
        load_config({**env, "TIME_ZONE": unknown})
    assert unknown not in str(error.value)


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


def test_load_config_reads_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "123")
    monkeypatch.setenv("YASNO_STREET", "Fictional Street")
    monkeypatch.setenv("YASNO_HOUSE", "7")
    monkeypatch.setenv("NOTIFICATION_HISTORY_PATH", str(tmp_path / "history.sqlite"))
    assert load_config().allowed_telegram_user_ids == (123,)


@pytest.mark.parametrize(
    "missing", ["YASNO_STREET", "YASNO_HOUSE", "NOTIFICATION_HISTORY_PATH"]
)
def test_schedule_configuration_is_required(missing: str, tmp_path: Path) -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": _TOKEN,
        "ALLOWED_TELEGRAM_USER_IDS": "123",
        "YASNO_STREET": "Fictional Street",
        "YASNO_HOUSE": "7",
        "NOTIFICATION_HISTORY_PATH": str(tmp_path / "history.sqlite"),
    }
    env.pop(missing)
    with pytest.raises(ConfigError):
        load_config(env)


def test_load_config_without_schedule() -> None:
    config = load_config(
        {"TELEGRAM_BOT_TOKEN": _TOKEN, "ALLOWED_TELEGRAM_USER_IDS": "123"}
    )
    assert config.yasno is None
    assert config.hikvision is None


def test_hikvision_configuration_is_optional_and_keeps_credentials_private() -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": _TOKEN,
        "ALLOWED_TELEGRAM_USER_IDS": "123",
        "HIKVISION_ADDRESS": "https://recorder.example.invalid:8443",
        "HIKVISION_USERNAME": "fictional-operator",
        "HIKVISION_PASSWORD": " fictional-password ",
    }
    config = load_config(env)
    assert config.hikvision is not None
    assert config.hikvision.recorder.address == env["HIKVISION_ADDRESS"]
    assert config.hikvision.recorder.username == env["HIKVISION_USERNAME"]
    assert config.hikvision.password == env["HIKVISION_PASSWORD"]
    assert all(value not in repr(config.hikvision) for value in tuple(env.values())[2:])

    for key in ("HIKVISION_ADDRESS", "HIKVISION_USERNAME", "HIKVISION_PASSWORD"):
        with pytest.raises(ConfigError, match=key):
            load_config({name: value for name, value in env.items() if name != key})

    with pytest.raises(ConfigError, match="HIKVISION_ADDRESS") as error:
        load_config(
            {**env, "HIKVISION_ADDRESS": "http://operator:secret@recorder.invalid"}
        )
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("key_id", "api_token", "warns"),
    [
        (None, None, False),
        ("fixture-key-id", "fixture_api-token", False),
        ("fixture-key-id", None, True),
        (None, "fixture_api-token", True),
        ("../fixture-key-id", "fixture_api-token", True),
        ("fixture-key-id", "fixture\r\napi-token", True),
        ("fixture-key-id", "", True),
    ],
)
def test_optional_turn_env_preserves_hikvision_configuration(
    key_id: str | None,
    api_token: str | None,
    warns: bool,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": _TOKEN,
        "ALLOWED_TELEGRAM_USER_IDS": "123",
        "HIKVISION_ADDRESS": "recorder.example.invalid",
        "HIKVISION_USERNAME": "fictional-operator",
        "HIKVISION_PASSWORD": "fictional-password",
        "HIKVISION_VIEWER_EMAILS": "hnb.fixture.turn@gmail.com",
        "HIKVISION_VIEWER_DATA_DIRECTORY": str(tmp_path),
    }
    if key_id is not None:
        env["HIKVISION_TURN_KEY_ID"] = key_id
    if api_token is not None:
        env["HIKVISION_TURN_API_TOKEN"] = api_token
    config = load_config(env)
    hikvision = config.hikvision
    assert hikvision is not None
    assert hikvision.password == env["HIKVISION_PASSWORD"]
    assert hikvision.viewer_emails == (env["HIKVISION_VIEWER_EMAILS"],)
    assert hikvision.viewer_data_directory == tmp_path
    assert config.allowed_telegram_user_ids == (123,)
    assert ("Hikvision TURN is disabled" in caplog.text) is warns
    if key_id and api_token and not warns:
        assert hikvision.turn == CloudflareTurnConfig(key_id, api_token)
        assert key_id not in repr(hikvision.turn)
        assert api_token not in repr(hikvision.turn)
    else:
        assert hikvision.turn is None
    for value in (key_id, api_token):
        if value:
            assert value not in caplog.text


def test_optional_deye_configuration() -> None:
    from app.core.config import DeyeConfig

    base = {"TELEGRAM_BOT_TOKEN": _TOKEN, "ALLOWED_TELEGRAM_USER_IDS": "123"}
    assert load_config(base).deye is None
    config = load_config(dict(base, DEYE_HOST="inverter.example.invalid"))
    assert config.deye == DeyeConfig("inverter.example.invalid", port=502, unit_id=1)
    assert config.yasno is None
    custom = load_config(
        dict(
            base,
            DEYE_HOST="inverter.example.invalid",
            DEYE_PORT="1502",
            DEYE_UNIT_ID="2",
        )
    )
    assert custom.deye == DeyeConfig("inverter.example.invalid", port=1502, unit_id=2)


@pytest.mark.parametrize(
    "settings",
    [
        {"DEYE_HOST": ""},
        {"DEYE_PORT": "502"},
        {"DEYE_HOST": "bad host"},
        {"DEYE_HOST": "inverter.example.invalid:502"},
        {"DEYE_HOST": "[2001:db8::1]:502"},
        {"DEYE_HOST": "inverter..example.invalid"},
        {"DEYE_HOST": "999.999.999.999"},
        {"DEYE_HOST": "inverter.example.invalid", "DEYE_PORT": "0"},
        {"DEYE_HOST": "inverter.example.invalid", "DEYE_PORT": "65536"},
        {"DEYE_HOST": "inverter.example.invalid", "DEYE_UNIT_ID": "0"},
        {"DEYE_HOST": "inverter.example.invalid", "DEYE_UNIT_ID": "248"},
        {"DEYE_HOST": "inverter.example.invalid", "DEYE_PORT": "abc"},
    ],
)
def test_invalid_deye_configuration_is_rejected(settings: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="DEYE"):
        load_config(
            dict(
                {"TELEGRAM_BOT_TOKEN": _TOKEN, "ALLOWED_TELEGRAM_USER_IDS": "123"},
                **settings,
            )
        )


@pytest.mark.parametrize("host", ["192.0.2.10", "2001:db8::1"])
def test_deye_config_accepts_ip_with_separate_port(host: str) -> None:
    config = load_config(
        {
            "TELEGRAM_BOT_TOKEN": _TOKEN,
            "ALLOWED_TELEGRAM_USER_IDS": "123",
            "DEYE_HOST": host,
            "DEYE_PORT": "1502",
        }
    )
    assert config.deye is not None
    assert (config.deye.host, config.deye.port) == (host, 1502)
