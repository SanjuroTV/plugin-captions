import pytest

from tests.conftest import *  # noqa: F403  (Sanjuro's test server and accounts)


@pytest.fixture(autouse=True)
def libraries_here(request, monkeypatch):
    """The queue waits for faster-whisper, which no test runs. One marked `without_libraries` still does."""
    from sanjuro.plugin_host import libraries

    if "without_libraries" not in request.fixturenames:
        monkeypatch.setattr(libraries, "missing", lambda name: False)


@pytest.fixture
def without_libraries():
    """The server hasn't downloaded them."""
