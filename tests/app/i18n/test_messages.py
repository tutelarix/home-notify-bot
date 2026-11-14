import pytest

from app.i18n.messages import translate


def test_translate_defaults_to_ukrainian() -> None:
    assert translate("configuration.valid") == "Конфігурацію перевірено."


def test_translate_falls_back_to_ukrainian() -> None:
    assert translate("configuration.valid", locale="fr") == "Конфігурацію перевірено."


def test_translate_reports_unknown_message() -> None:
    with pytest.raises(KeyError, match="unknown.message"):
        translate("unknown.message")
