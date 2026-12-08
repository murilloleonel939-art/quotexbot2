"""Fixtures comunes de los tests de quotexbot."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
# Las 50 señales de evidencia viven ahora en el repo de tests (datos de señal,
# sin credenciales ni cookies). `recon/` queda como fallback local porque está
# ignorado por git: en un clon limpio no existe.
GOLDEN_DIR = FIXTURES / "golden_signals"
GOLDEN_FALLBACK_DIR = ROOT / "recon"
GOLDEN_PATTERN = "gsig*.json"


def golden_files() -> list[Path]:
    files = sorted(GOLDEN_DIR.glob(GOLDEN_PATTERN))
    if files:
        return files
    return sorted(GOLDEN_FALLBACK_DIR.glob(GOLDEN_PATTERN))


def load_golden(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def goldens() -> list[tuple[Path, dict]]:
    files = golden_files()
    assert files, (
        "no hay señales de evidencia: falta tests/fixtures/golden_signals/gsig*.json "
        "(y no existe el fallback recon/gsig*.json)"
    )
    return [(path, load_golden(path)) for path in files]


@pytest.fixture()
def chart_payload() -> dict:
    return json.loads((FIXTURES / "chart_sample.json").read_text(encoding="utf-8"))


def make_candles(opens: list[float], closes: list[float]) -> list[dict]:
    """Velas sintéticas M1 con high/low envolventes."""
    candles = []
    for index, (open_, close) in enumerate(zip(opens, closes)):
        candles.append(
            {
                "from": 1_700_000_000 + index * 60,
                "open": open_,
                "close": close,
                "high": max(open_, close) + 0.01,
                "low": min(open_, close) - 0.01,
                "volume": 1.0,
                "to": 1_700_000_000 + index * 60 + 59,
            }
        )
    return candles
