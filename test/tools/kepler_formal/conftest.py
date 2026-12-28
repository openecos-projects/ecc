"""Keep kepler-formal caches out of the user's cache directory."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def cache_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path_factory.mktemp("kepler-cache")
    monkeypatch.setenv("XDG_CACHE_HOME", str(home))
    return home
