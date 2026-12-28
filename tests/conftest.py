"""Isolate offline unit tests from local ``.env`` variables loaded at import time."""

from __future__ import annotations

from pathlib import Path

import pytest
from dotenv import dotenv_values

from shared.config import get_settings

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
_DOTENV_KEYS: tuple[str, ...] = (
    tuple(dotenv_values(_ENV_PATH).keys()) if _ENV_PATH.is_file() else ()
)


@pytest.fixture(autouse=True)
def _isolate_from_local_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove keys imported from ``.env`` so ``Settings(_env_file=None)`` stays offline."""
    for key in _DOTENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
