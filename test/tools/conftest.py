"""Shared doubles for physical steps that publish staged snapshots."""

from unittest.mock import Mock

import pytest


@pytest.fixture
def thumbnail_renderer(monkeypatch):
    def install(data=b"PNG"):
        def render(bundle, output):
            assert bundle.is_file()
            output.write_bytes(data)
            return True

        renderer = Mock(side_effect=render)
        monkeypatch.setattr("chipcompiler.tools.ecc.snapshot.render_thumbnail", renderer)
        return renderer

    return install
