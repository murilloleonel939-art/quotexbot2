"""Tests de configuración: defaults, overrides y (sobre todo) que no filtre secretos."""

from __future__ import annotations

import pytest

from engine.config import DEFAULT_CONFIG_PATH, Config, apply_overrides, load_config

SECRET_VALUES = {
    "password": "P4ssw0rd-secreta",
    "proxy_pass": "proxy-secreto",
    "proxy_user": "usuario-proxy",
    "email": "correo@secreto.test",
    "proxy": "http://proxy.interno:9999",
}


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    for env in list(os_environ()):
        if env.startswith("QB_"):
            monkeypatch.delenv(env, raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(
        "broker:\n"
        '  email: "correo@secreto.test"\n'
        '  password: "P4ssw0rd-secreta"\n'
        '  proxy: "http://proxy.interno:9999"\n'
        '  proxy_user: "usuario-proxy"\n'
        '  proxy_pass: "proxy-secreto"\n'
        "  bridge_port: 8899\n"
        "risk:\n"
        "  mode: paper\n",
        encoding="utf-8",
    )
    return load_config(path)


def os_environ():
    import os

    return os.environ.keys()


def test_defaults_without_file(tmp_path):
    cfg = load_config(tmp_path / "nope.yaml")
    assert cfg.mode == "paper"
    assert cfg.engine["window"] == 15
    assert cfg.engine["min_base"] == 66.67
    assert cfg.has_credentials() is False
    assert cfg.path is None


def test_loads_yaml_values(cfg):
    assert cfg.has_credentials() is True
    assert cfg.broker["bridge_port"] == 8899
    assert cfg.mode == "paper"


def test_sanitized_hides_every_secret(cfg):
    safe = cfg.sanitized()
    blob = repr(safe)
    for value in SECRET_VALUES.values():
        assert value not in blob, f"se filtró {value!r} en /api/settings"
    assert safe["broker"]["has_credentials"] is True
    assert safe["broker"]["has_proxy"] is True
    assert "password" not in safe["broker"]
    assert "email" not in safe["broker"]


def test_env_overrides_yaml(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("risk:\n  mode: paper\n", encoding="utf-8")
    monkeypatch.setenv("QB_MODE", "real")
    monkeypatch.setenv("QB_MIN_BASE", "70.5")
    cfg = load_config(path)
    assert cfg.mode == "real"
    assert cfg.engine["min_base"] == 70.5


def test_real_mode_needs_flag_and_confirmation(cfg):
    cfg.data["risk"]["mode"] = "real"
    assert cfg.is_real is False          # falta allow_real
    cfg.data["risk"]["allow_real"] = True
    assert cfg.is_real is False          # falta confirmación en UI
    cfg.real_mode_armed = True
    assert cfg.is_real is True


def test_apply_overrides_only_allowed_keys(cfg):
    apply_overrides(
        cfg,
        {
            "engine": {"min_base": 70, "password": "no-deberia-entrar"},
            "risk": {"entry_amount": 3, "mode": "real"},
        },
    )
    assert cfg.engine["min_base"] == 70
    assert cfg.risk["entry_amount"] == 3
    assert cfg.risk["mode"] == "paper"          # mode no es ajustable por esta vía
    assert "password" not in cfg.engine


def test_apply_overrides_ignores_bad_shapes(cfg):
    apply_overrides(cfg, {"engine": "nope", "risk": None})
    assert cfg.engine["min_base"] == 66.67


def test_data_and_charts_dirs_are_paths(cfg):
    assert str(cfg.data_dir).endswith("data")
    assert str(cfg.charts_dir).endswith("charts")


def test_default_config_path_is_gitignored():
    """`config.yaml` con credenciales no debe versionarse."""
    ignore = (DEFAULT_CONFIG_PATH.parent / ".gitignore").read_text(encoding="utf-8")
    assert "config.yaml" in ignore.split()
    assert ".env" in ignore.split()


def _local_secrets() -> list[str]:
    """Credenciales reales del `config.yaml`/entorno locales, si existen.

    No se escriben literales en el test (el propio test aparecería en el
    escaneo de secretos del repo): se leen de la configuración local, que no se
    versiona. En un clon limpio la lista sale vacía y sólo queda la comprobación
    estructural de abajo.
    """
    local = load_config(DEFAULT_CONFIG_PATH)
    values = [
        local.broker.get("email"),
        local.broker.get("password"),
        local.broker.get("proxy_user"),
        local.broker.get("proxy_pass"),
    ]
    return [str(value) for value in values if value and len(str(value)) >= 6]


def test_example_config_has_no_real_credentials():
    """`config.example.yaml` sólo lleva placeholders, nunca credenciales."""
    text = (DEFAULT_CONFIG_PATH.parent / "config.example.yaml").read_text(encoding="utf-8")
    for secret in _local_secrets():
        assert secret not in text, "config.example.yaml contiene una credencial real"
    assert "<QUOTEX_EMAIL>" in text or "tu-correo" in text


def _source_files():
    root = DEFAULT_CONFIG_PATH.parent
    files = (
        list((root / "engine").rglob("*.py"))
        + list((root / "app").rglob("*.py"))
        + list((root / "bridge").rglob("*.js"))
    )
    return [path for path in files if "__pycache__" not in str(path)]


def test_no_hardcoded_credentials_in_source():
    """Ninguna credencial real aparece en el código fuente ni en los tests."""
    secrets = _local_secrets()
    checked = 0
    for path in _source_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for secret in secrets:
            assert secret not in text, f"credencial hardcodeada en {path}"
        checked += 1
    assert checked > 5


def test_no_credentials_in_versioned_docs():
    """El spec saneado y el README no filtran credenciales."""
    secrets = _local_secrets()
    for name in ("SPEC_CONSTRUCCION.md", "README.md", "ARQUITECTURA_REVERSO.md"):
        path = DEFAULT_CONFIG_PATH.parent / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for secret in secrets:
            assert secret not in text, f"{name} filtra una credencial"


def test_spec_uses_placeholders():
    """El spec versionado usa placeholders para email, password y proxy."""
    text = (DEFAULT_CONFIG_PATH.parent / "SPEC_CONSTRUCCION.md").read_text(encoding="utf-8")
    for placeholder in ("<QUOTEX_EMAIL>", "<QUOTEX_PASSWORD>", "<PROXY_USER>", "<PROXY_PASS>"):
        assert placeholder in text, f"falta el placeholder {placeholder}"
    # El host y el puerto del proxy no son secretos: deben seguir documentados.
    assert "isp.decodo.com:10001" in text
