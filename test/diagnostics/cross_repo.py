"""Prerequisites for the optional diagnostic consumer tests."""

import os
import shutil
from pathlib import Path

import pytest

ERROR_CORE_DIST = "ecc_web/packages/error-core/dist/index.js"


def require_consumer_repos() -> Path:
    if os.environ.get("ECOS_CROSS_REPO_TESTS") != "1":
        pytest.skip("Set ECOS_CROSS_REPO_TESTS=1 to run external consumer tests")
    ecc = Path(__file__).resolve().parents[2]
    root = Path(os.environ.get("ECOS_REPOS_ROOT", ecc.parent.parent)).resolve()
    dist = root / ERROR_CORE_DIST
    if not dist.is_file() or not shutil.which("node"):
        pytest.skip(f"Requires Node and built @ecos/error-core at {dist}")
    return root
