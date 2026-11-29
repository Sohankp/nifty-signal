import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BACKGROUND_REFRESH", "false")
os.environ.setdefault("DATA_MODE", "mock")

from app.config import Settings  # noqa: E402
from app.engine.spec import load_spec  # noqa: E402
from app.providers.mock import MockProvider  # noqa: E402


@pytest.fixture(scope="session")
def settings():
    return Settings(DATA_MODE="mock", MOCK_SEED=7, MOCK_SIM_TIME="10:30", BACKGROUND_REFRESH=False)


@pytest.fixture(scope="session")
def spec(settings):
    return load_spec(settings.SPEC_PATH)


@pytest.fixture(scope="session")
def snapshot(settings):
    return MockProvider(settings).get_snapshot()
