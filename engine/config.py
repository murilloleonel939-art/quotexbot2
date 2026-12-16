"""Carga de configuración de quotexbot.

Prioridad: valores por defecto < `config.yaml` < variables de entorno.

Las credenciales del broker **nunca** se hardcodean en el código: viven en
`config.yaml` (no versionado) o en variables de entorno. Este módulo expone
`Config.sanitized()` para que la API y la UI jamás las devuelvan.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"

SECRET_KEYS = {"password", "proxy_pass", "proxy_user", "email", "session", "proxy"}

DEFAULTS: dict[str, Any] = {
    "broker": {
        "email": "",
        "password": "",
        "is_demo": 1,
        "proxy": "",
        "proxy_user": "",
        "proxy_pass": "",
        "bridge_port": 8899,
        "wname": "",
    },
    "engine": {
        "timeframe": 60,
        "window": 15,
        "min_base": 66.67,
        "min_payout": 0,
        # Activos OTC por barrido. 40 cubre divisas + metales + crypto OTC: con
        # 20, durante la sesión de mercados los 20 de mayor payout son los OTC
        # con su par real abierto y el filtro los descarta todos.
        "max_assets": 40,
        "asset_classes": ["cryptocurrency", "currency", "commodity", "stock"],
        "excluded_assets": [],
        "scan_interval": 60,
        "adx_approx": True,
        "stale_seconds": 45,
        # Margen tras el cierre de la vela antes de leer el resultado: evita
        # resolver con un cierre todavía parcial del servidor.
        "resolve_grace": 8,
        # Pasado este tiempo sin poder resolver, la señal se marca `unresolved`
        # en vez de quedar `pending` para siempre.
        "resolve_give_up": 900,
    },
    "risk": {
        "mode": "paper",
        "entry_amount": 1.0,
        "martingale": True,
        "martingale_levels": 1,
        "martingale_multiplier": 2.0,
        "daily_goal": 0,
        "daily_stop": 0,
        "max_ops_per_day": 20,
    },
    "app": {
        "host": "0.0.0.0",
        "port": 8000,
        "data_dir": "data",
        "charts_dir": "charts",
        "autostart_engine": True,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _env_overrides() -> dict[str, Any]:
    """Variables de entorno reconocidas (todas opcionales)."""
    mapping: dict[str, tuple[str, str, type]] = {
        "QB_EMAIL": ("broker", "email", str),
        "QB_PASSWORD": ("broker", "password", str),
        "QB_IS_DEMO": ("broker", "is_demo", int),
        "QB_PROXY": ("broker", "proxy", str),
        "QB_PROXY_USER": ("broker", "proxy_user", str),
        "QB_PROXY_PASS": ("broker", "proxy_pass", str),
        "QB_BRIDGE_PORT": ("broker", "bridge_port", int),
        "QB_MIN_BASE": ("engine", "min_base", float),
        "QB_MIN_PAYOUT": ("engine", "min_payout", float),
        "QB_MAX_ASSETS": ("engine", "max_assets", int),
        "QB_MODE": ("risk", "mode", str),
        "QB_ENTRY_AMOUNT": ("risk", "entry_amount", float),
        "QB_ALLOW_REAL": ("risk", "allow_real", lambda v: str(v).lower() in {"1", "true", "yes"}),
        "QB_APP_PORT": ("app", "port", int),
        "QB_AUTOSTART": ("app", "autostart_engine", lambda v: str(v).lower() in {"1", "true", "yes"}),
    }
    out: dict[str, Any] = {}
    for env, (section, key, caster) in mapping.items():
        raw = os.environ.get(env)
        if raw is None or raw == "":
            continue
        try:
            value = caster(raw)
        except (TypeError, ValueError):
            continue
        out.setdefault(section, {})[key] = value
    return out


@dataclass
class Config:
    data: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULTS))
    path: Path | None = None
    real_mode_armed: bool = False

    # --- acceso -----------------------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        return self.data.get(name, {})

    @property
    def broker(self) -> dict[str, Any]:
        return self.section("broker")

    @property
    def engine(self) -> dict[str, Any]:
        return self.section("engine")

    @property
    def risk(self) -> dict[str, Any]:
        return self.section("risk")

    @property
    def app(self) -> dict[str, Any]:
        return self.section("app")

    @property
    def mode(self) -> str:
        return str(self.risk.get("mode", "paper")).lower()

    @property
    def is_real(self) -> bool:
        """Modo real SOLO si hay flag explícito y confirmación armada."""
        return self.mode == "real" and bool(self.risk.get("allow_real")) and self.real_mode_armed

    @property
    def data_dir(self) -> Path:
        p = Path(self.app.get("data_dir", "data"))
        return p if p.is_absolute() else ROOT / p

    @property
    def charts_dir(self) -> Path:
        p = Path(self.app.get("charts_dir", "charts"))
        return p if p.is_absolute() else ROOT / p

    def has_credentials(self) -> bool:
        return bool(self.broker.get("email") and self.broker.get("password"))

    def sanitized(self) -> dict[str, Any]:
        """Vista segura para la API/UI: sin credenciales ni proxy."""
        data = copy.deepcopy(self.data)
        broker = data.setdefault("broker", {})
        for key in list(broker):
            if key in SECRET_KEYS:
                broker.pop(key, None)
        # Sólo informamos si hay credenciales, nunca su contenido.
        broker["has_credentials"] = self.has_credentials()
        broker["has_proxy"] = bool(self.broker.get("proxy"))
        data.setdefault("risk", {})["mode"] = self.mode
        data["risk"]["armed_real"] = self.real_mode_armed
        data["risk"]["allow_real"] = bool(self.risk.get("allow_real"))
        return data


def load_config(path: str | os.PathLike | None = None) -> Config:
    """Carga `config.yaml` (si existe) + overrides de entorno."""
    cfg_path = Path(path or os.environ.get("QB_CONFIG") or DEFAULT_CONFIG_PATH)
    data = copy.deepcopy(DEFAULTS)
    if cfg_path.exists():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{cfg_path}: el YAML raíz debe ser un mapa")
        data = _deep_merge(data, raw)
    data = _deep_merge(data, _env_overrides())
    return Config(data=data, path=cfg_path if cfg_path.exists() else None)


def apply_overrides(cfg: Config, patch: dict[str, Any]) -> Config:
    """Aplica cambios de ajustes desde la UI (sólo claves permitidas)."""
    allowed = {
        "engine": {"min_base", "min_payout", "max_assets", "excluded_assets", "excluded_classes", "scan_interval"},
        "risk": {
            "entry_amount",
            "martingale",
            "martingale_levels",
            "martingale_multiplier",
            "daily_goal",
            "daily_stop",
            "max_ops_per_day",
        },
    }
    merged = copy.deepcopy(cfg.data)
    for section, keys in allowed.items():
        incoming = (patch or {}).get(section) or {}
        if not isinstance(incoming, dict):
            continue
        for key, value in incoming.items():
            if key in keys:
                merged.setdefault(section, {})[key] = value
    cfg.data = merged
    return cfg


def save_settings(cfg: Config) -> None:
    """Persiste sólo los ajustes editables (nunca credenciales) si hay config.yaml."""
    if not cfg.path:
        return
    try:
        current = yaml.safe_load(cfg.path.read_text(encoding="utf-8")) or {}
    except Exception:
        current = {}
    if not isinstance(current, dict):
        current = {}
    for section in ("engine", "risk"):
        base = current.setdefault(section, {}) or {}
        for key, value in cfg.data.get(section, {}).items():
            if key in {"mode", "allow_real"}:
                continue
            base[key] = value
    cfg.path.write_text(yaml.safe_dump(current, sort_keys=False, allow_unicode=True), encoding="utf-8")
