from zoneinfo import ZoneInfo

import pytest


@pytest.fixture(scope="session")
def kyiv_zone() -> ZoneInfo:
    """
    Provide the Kyiv zone for tests of the default calendar and the YASNO source.

    :return: Shared time zone for Kyiv-based test data.
    """
    return ZoneInfo("Europe/Kyiv")
