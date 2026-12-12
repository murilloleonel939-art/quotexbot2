"""Login HTTP contra Quotex (bridge/login_http.py), sin navegador.

Comprobado ejecutando (por el dueño, contra https://quotex.com):
  - GET /en con `impersonate="chrome"` -> 200 y setea laravel_session/lang/__cf_bm.
  - POST /en/sign-in/ con `remember="1"` **string** -> 200, /trade y
    `window.settings = {...}` con `token`.
  - Respaldo: GET /api/v1/cabinets/digest -> `data.token`.

Estas pruebas **no** hacen red: todo va con sesiones simuladas.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "login_http", ROOT / "bridge" / "login_http.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lh = _load()

SETTINGS_HTML = (
    "<html><head></head><body>"
    '<script>window.settings = {"token":"TOKEN_DE_SETTINGS","isDemo":0,'
    '"api":"https://api.quotex.com"};</script>'
    "</body></html>"
)


class FakeResponse:
    def __init__(self, text="", status_code=200, url="", json_data=None, headers=None):
        self.text = text
        self.status_code = status_code
        self.url = url
        self._json = json_data
        self.headers = headers or {}

    def json(self):
        if self._json is None:
            raise ValueError("sin JSON")
        return self._json


class FakeCookie:
    def __init__(self, name, value, domain=".quotex.com"):
        self.name = name
        self.value = value
        self.domain = domain


class FakeCookies:
    def __init__(self, cookies):
        self.jar = list(cookies)


class FakeSession:
    """Sesión simulada: responde por URL exacta y registra las peticiones."""

    def __init__(self, routes, error=None):
        self.routes = dict(routes)
        self.error = error
        self.headers: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.cookies = FakeCookies(
            [
                FakeCookie("laravel_session", "abc"),
                FakeCookie("lang", "en"),
                FakeCookie("__cf_bm", "bm"),
            ]
        )

    def _respond(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if self.error is not None:
            raise self.error
        if url not in self.routes:
            raise AssertionError(f"URL no prevista: {url}")
        return self.routes[url]

    def get(self, url, **kwargs):
        return self._respond("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._respond("POST", url, kwargs)


def _routes(**overrides):
    """Rutas 200 del flujo feliz; `overrides` cambia sólo lo que interesa."""
    routes = {
        "https://quotex.com/en": FakeResponse(text="<html>home</html>", url="https://quotex.com/en"),
        "https://quotex.com/en/sign-in/modal/": FakeResponse(
            text='<form><input type="hidden" name="_token" value="CSRF123"></form>',
            url="https://quotex.com/en/sign-in/modal/",
        ),
        "https://quotex.com/en/sign-in/": FakeResponse(
            text=SETTINGS_HTML, url="https://quotex.com/en/trade"
        ),
    }
    routes.update(overrides)
    return routes


def _payload(**overrides):
    data = {"email": "a@b.c", "password": "secreto", "is_demo": 0}
    data.update(overrides)
    return data


# --- 1. parser del CSRF ---------------------------------------------------
def test_extract_csrf_token_del_html():
    html = (
        '<div><input class="x" type="hidden" name="_token" value="abc123" />'
        '<input type="hidden" value="otro" name="_token" /></div>'
    )
    assert lh.extract_csrf_token(html) == "abc123"
    # `value` antes que `name` también vale (el HTML real no garantiza orden).
    assert lh.extract_csrf_token('<input value="CSRF789" name="_token">') == "CSRF789"


def test_extract_csrf_token_sin_token_devuelve_none():
    assert lh.extract_csrf_token("<form></form>") is None
    assert lh.extract_csrf_token("") is None


# --- 2. parser de window.settings -----------------------------------------
def test_extract_settings_token_saca_el_token():
    assert lh.extract_settings_token(SETTINGS_HTML) == "TOKEN_DE_SETTINGS"


def test_extract_settings_token_sin_token_devuelve_none():
    sin_token = '<script>window.settings = {"isDemo":1};</script>'
    assert lh.extract_settings_token(sin_token) is None
    assert lh.extract_settings_token("<html></html>") is None


# --- flujo completo (sesión simulada) -------------------------------------
def test_login_envia_remember_como_string_y_guarda_cookies():
    session = FakeSession(_routes())
    record = lh.run_login(_payload(), session=session)

    assert record["ssid"] == "TOKEN_DE_SETTINGS"
    post = [call for call in session.calls if call[0] == "POST"][0]
    body = post[2]["data"]
    assert body["_token"] == "CSRF123"
    assert body["remember"] == "1"
    assert isinstance(body["remember"], str)
    assert post[2]["headers"]["Origin"] == "https://quotex.com"

    assert record["cookies"] == [
        {"name": "laravel_session", "value": "abc", "domain": ".quotex.com"},
        {"name": "lang", "value": "en", "domain": ".quotex.com"},
        {"name": "__cf_bm", "value": "bm", "domain": ".quotex.com"},
    ]
    assert record["user_agent"]
    assert record["saved_at"] > 0


# --- 3. respaldo por /digest ----------------------------------------------
def test_login_usa_digest_si_no_hay_window_settings():
    routes = _routes(
        **{
            "https://quotex.com/en/sign-in/": FakeResponse(
                text="<html>sin settings</html>", url="https://quotex.com/en/trade"
            ),
            "https://quotex.com/api/v1/cabinets/digest": FakeResponse(
                json_data={"data": {"token": "TOKEN_DE_DIGEST"}},
                url="https://quotex.com/api/v1/cabinets/digest",
            ),
        }
    )
    record = lh.run_login(_payload(), session=FakeSession(routes))
    assert record["ssid"] == "TOKEN_DE_DIGEST"


def test_extract_digest_token_formas():
    assert lh.extract_digest_token({"data": {"token": "x"}}) == "x"
    assert lh.extract_digest_token({"token": "y"}) == "y"
    assert lh.extract_digest_token({"data": {}}) is None
    assert lh.extract_digest_token(None) is None


# --- 4. fallo de red no invalida el SSID ----------------------------------
def _network_error():
    # Se usa la excepción real de curl_cffi si está; si no, una genérica.
    try:
        from curl_cffi.requests.exceptions import ConnectionError as CurlConnError

        return CurlConnError("proxy caído")
    except Exception:  # noqa: BLE001
        return ConnectionError("proxy caído")


def test_fallo_de_red_tiene_codigo_propio_y_no_es_auth(tmp_path):
    session = FakeSession({}, error=_network_error())
    out = tmp_path / "ssid.json"
    with pytest.raises(lh.LoginError) as excinfo:
        lh.run_login(_payload(out=str(out)), session=session)

    assert excinfo.value.code == lh.EXIT_NETWORK
    assert excinfo.value.code != lh.EXIT_AUTH
    # Nada de marcadores de "sesión inválida": el supervisor no debe tirar el SSID.
    assert "rechaz" not in str(excinfo.value).lower()
    assert "unauthorized" not in str(excinfo.value).lower()
    assert "caduc" not in str(excinfo.value).lower()


def test_main_red_fallida_sale_con_2_y_no_escribe_ssid(tmp_path, monkeypatch):
    out = tmp_path / "ssid.json"
    previo = json.dumps({"ssid": "SSID_ANTERIOR", "ts": 1.0})
    out.write_text(previo, encoding="utf-8")

    class SesionCaida:
        headers: dict[str, str] = {}
        cookies = FakeCookies([])

        def get(self, url, **kwargs):
            raise _network_error()

        def post(self, url, **kwargs):
            raise _network_error()

    monkeypatch.setattr(lh, "_build_session", lambda *args, **kwargs: SesionCaida())
    code = lh.main(["--json", json.dumps(_payload(out=str(out)))])

    assert code == lh.EXIT_NETWORK
    assert out.read_text(encoding="utf-8") == previo


def test_2fa_pide_codigo_y_sale_con_3(tmp_path):
    routes = _routes(
        **{
            "https://quotex.com/en/sign-in/": FakeResponse(
                text='<form><input name="keep_code" type="text"></form>',
                url="https://quotex.com/en/sign-in",
            )
        }
    )
    with pytest.raises(lh.LoginError) as excinfo:
        lh.run_login(_payload(), session=FakeSession(routes))
    assert excinfo.value.code == lh.EXIT_AUTH
    assert "2fa" in str(excinfo.value).lower()


def test_proxy_con_credenciales_se_compone_bien():
    assert lh.build_proxy_url("") == ""
    assert lh.build_proxy_url("http://1.2.3.4:8000") == "http://1.2.3.4:8000"
    assert (
        lh.build_proxy_url("http://1.2.3.4:8000", "user", "p@ss:word")
        == "http://user:p%40ss%3Aword@1.2.3.4:8000"
    )
    # Credenciales ya incluidas en la URL: no se tocan.
    assert (
        lh.build_proxy_url("http://u:p@1.2.3.4:8000", "otro", "otra")
        == "http://u:p@1.2.3.4:8000"
    )
