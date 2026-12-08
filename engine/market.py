"""Universo de activos y filtros.

Registro de `instruments/list` (verificado en vivo, `qx/QX_ACCESO.md` §5)::

    [id, symbol, display_name, class, ?, payout, ...]
      0     1          2             3    4    5

El servidor manda 92 instrumentos, 62 OTC. El original barre 18-19 OTC; el
criterio exacto de ese recorte **no** está documentado (ARQUITECTURA §12.3/12.4),
así que aquí el recorte es configurable (`min_payout`, `max_assets`, exclusiones
y clases) y se ordena por payout descendente: es una decisión de implementación,
no una regla del original.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

OTC_SUFFIX = "_otc"


@dataclass
class Instrument:
    id: int | None
    symbol: str
    display: str
    klass: str
    payout: float

    @property
    def is_otc(self) -> bool:
        return self.symbol.lower().endswith(OTC_SUFFIX)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "display": self.display,
            "class": self.klass,
            "payout": self.payout,
            "otc": self.is_otc,
        }


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_instrument(row: Iterable[Any]) -> Instrument | None:
    """Convierte una fila de `instruments/list` en `Instrument`."""
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    symbol = row[1]
    if not isinstance(symbol, str) or not symbol:
        return None
    raw_id = row[0]
    try:
        inst_id = int(raw_id)
    except (TypeError, ValueError):
        inst_id = None
    return Instrument(
        id=inst_id,
        symbol=symbol,
        display=str(row[2] or symbol),
        klass=str(row[3] or "").lower(),
        payout=_num(row[5]),
    )


def parse_instruments(rows: Iterable[Iterable[Any]] | None) -> list[Instrument]:
    out: list[Instrument] = []
    for row in rows or []:
        inst = parse_instrument(row)
        if inst is not None:
            out.append(inst)
    return out


def select_assets(
    instruments: Iterable[Instrument],
    *,
    min_payout: float = 0.0,
    max_assets: int = 20,
    excluded: Iterable[str] | None = None,
    classes: Iterable[str] | None = None,
    otc_only: bool = True,
) -> list[Instrument]:
    """Aplica los filtros configurables y devuelve el universo a barrer."""
    excluded_set = {str(a).lower() for a in (excluded or []) if a}
    class_set = {str(c).lower() for c in (classes or []) if c}
    selected: list[Instrument] = []
    for inst in instruments:
        if otc_only and not inst.is_otc:
            continue
        if inst.symbol.lower() in excluded_set:
            continue
        if class_set and inst.klass not in class_set:
            continue
        if inst.payout < min_payout:
            continue
        selected.append(inst)
    selected.sort(key=lambda i: (-i.payout, i.symbol))
    if max_assets and max_assets > 0:
        selected = selected[:max_assets]
    return selected
