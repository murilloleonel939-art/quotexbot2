#!/usr/bin/env python3
"""Login HTTP a Quotex con `curl_cffi`: sin navegador.

Orden del dueño: «Sin que abra el Chrome para pedir login; usar Chrome solo
para el WebSocket». Este script hace el login con peticiones HTTP con
fingerprint de navegador y deja el token y las cookies en `ssid.json`, que es
lo que ya lee el supervisor. Chromium sólo se usa después, para abrir el WS.

Flujo (comprobado ejecutando contra https://quotex.com por el dueño):

  1. `GET /en` con `impersonate="chrome"` -> 200 y setea `laravel_session`,
     `lang`, `__cf_bm`. (Con `impersonate="firefox133"` da 403.)
  2. `GET /en/sign-in/modal/` -> 200; el CSRF sale del `<input name="_token">`.
  3. `POST /en/sign-in/` con `_token`, `email`, `password` y `remember="1"`
     (**string**: como entero no autenticaba) -> 200, `/trade`, y el HTML trae
     `window.settings = {...}` con `token`.
  4. Respaldo si no hubiera `window.settings`: `GET /api/v1/cabinets/digest`
     -> `data.token`.
  5. Se guardan `token`, `cookies` (name/value/domain), `user_agent` y
     `saved_at` para que el stream las inyecte en Chromium.

Tiempo medido del login HTTP: ~0,84 s (el navegador tardaba 45–90 s).

Uso:
  python3 bridge/login_http.py --json '{"email":"...","password":"...","out":"data/ssid.json"}'

Códigos de salida (contrato con engine/supervisor.py):
  0 = token obtenido y guardado
  2 = red/proxy/forma de la respuesta: **no** significa que el SSID no valga
  3 = credenciales rechazadas o 2FA manual pendiente
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from urllib.parse import quote, urlsplit, urlunsplit

BASE_URL = "https://quotex.com"
HOME_PATH = "/en"
MODAL_PATH = "/en/sign-in/modal/"
SIGNIN_PATH = "/en/sign-in/"
DIGEST_PATH = "/api/v1/cabinets/digest"
QUOTEX_DOMAIN = ".quotex.com"

# `chrome` es el que midió 200; `firefox133` (el del script de referencia) da
# 403. Configurable con `impersonate` en el payload o `QB_IMPERSONATE`.
DEFAULT_IMPERSONATE = "chrome"
# Mismo UA por defecto que usa bridge/stream.js: si curl y Chromium no
# presentan el mismo User-Agent, `cf_clearance` no vale en el navegador y el
# challenge vuelve. Se puede forzar con `user_agent` en el payload o
# `QB_USER_AGENT`; con cadena vacía no se toca el UA que pone curl_cffi.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/151.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 20.0

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NETWORK = 2
EXIT_AUTH = 3

NAV_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
FORM_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
}

_TOKEN_NAME_FIRST = re.compile(
    r"<input\b[^>]*?name=[\"']_token[\"'][^>]*?value=[\"']([^\"']+)[\"']",
    re.IGNORECASE | re.DOTALL,
)
_TOKEN_VALUE_FIRST = re.compile(
    r"<input\b[^>]*?value=[\"']([^\"']+)[\"'][^>]*?name=[\"']_token[\"']",
    re.IGNORECASE | re.DOTALL,
)
_SETTINGS_TOKEN = re.compile(r"[\"']?token[\"']?\s*:\s*[\"']([^\"']+)[\"']")


class LoginError(RuntimeError):
    """Fallo con código de salida: `code` decide qué hace el supervisor."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# --- parsers ---------------------------------------------------------------
def extract_csrf_token(html: str | None) -> str | None:
    """Saca el `_token` del `<input>` del formulario (el orden no es fijo)."""
    if not html:
        return None
    for pattern in (_TOKEN_NAME_FIRST, _TOKEN_VALUE_FIRST):
        match = pattern.search(html)
        if match:
            return match.group(1)
    return None


def _balanced_object(text: str, start: int) -> str | None:
    """Devuelve el objeto `{...}` que empieza en `start`, respetando strings."""
    depth = 0
    quote_char = ""
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote_char:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote_char:
                quote_char = ""
            continue
        if char in "\"'":
            quote_char = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def extract_settings_token(html: str | None) -> str | None:
    """Saca `token` de `window.settings = {...}`; None si no está."""
    if not html:
        return None
    index = html.find("window.settings")
    if index == -1:
        return None
    brace = html.find("{", index)
    if brace == -1:
        return None
    block = _balanced_object(html, brace)
    if not block:
        return None
    try:
        data = json.loads(block)
    except ValueError:
        data = None
    if isinstance(data, dict):
        token = data.get("token")
        if isinstance(token, str) and token:
            return token
    # El bloque real puede no ser JSON estricto (claves sin comillas, comillas
    # simples): se acepta el literal `token:` dentro del objeto.
    match = _SETTINGS_TOKEN.search(block)
    return match.group(1) if match else None


def extract_digest_token(payload) -> str | None:
    """Token desde `/api/v1/cabinets/digest` (`data.token`)."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    candidates = [data.get("token") if isinstance(data, dict) else None, payload.get("token")]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


# --- configuración ---------------------------------------------------------
def build_proxy_url(proxy: str | None, user: str | None = "", password: str | None = "") -> str:
    """URL de proxy con credenciales, como la resolvía Chromium en login.js."""
    proxy = (proxy or "").strip()
    if not proxy:
        return ""
    if not user:
        return proxy
    parts = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    if parts.username:
        return proxy  # ya lleva credenciales: no se pisan
    netloc = f"{quote(str(user), safe='')}:{quote(str(password or ''), safe='')}"
    netloc += f"@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme or "http", netloc, parts.path, parts.query, parts.fragment))


def resolve_user_agent(raw: str | None = None) -> str:
    """UA del payload, si no `QB_USER_AGENT`, si no el mismo del stream."""
    if raw is not None:
        return str(raw).strip()
    env = os.environ.get("QB_USER_AGENT")
    if env is not None:
        return env.strip()
    return DEFAULT_USER_AGENT


def _apply_user_agent(session, user_agent: str) -> None:
    if not user_agent:
        return
    try:
        headers = session.headers
        headers["User-Agent"] = user_agent
    except Exception:  # noqa: BLE001 - un mock o una sesión rara no debe romper
        pass


def cookies_from_session(session) -> list[dict]:
    """Cookies de la sesión como `{name, value, domain}` (lo que inyecta Chromium)."""
    jar = getattr(getattr(session, "cookies", None), "jar", None)
    if jar is None:
        return []
    cookies: list[dict] = []
    for item in list(jar):
        if isinstance(item, dict):
            name, value, domain = item.get("name"), item.get("value"), item.get("domain")
        else:
            name = getattr(item, "name", None)
            value = getattr(item, "value", None)
            domain = getattr(item, "domain", None)
        if not name or value is None:
            continue
        cookies.append(
            {
                "name": str(name),
                "value": str(value),
                "domain": str(domain or QUOTEX_DOMAIN),
            }
        )
    return cookies


def _build_session(impersonate: str, proxy_url: str, user_agent: str):
    """Sesión real con `curl_cffi` (import diferido: las pruebas no la necesitan)."""
    from curl_cffi import requests as curl_requests

    kwargs: dict = {"impersonate": impersonate}
    if proxy_url:
        kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
    session = curl_requests.Session(**kwargs)
    _apply_user_agent(session, user_agent)
    return session


def _status(response) -> int:
    return int(getattr(response, "status_code", 200) or 200)


def _text(response) -> str:
    body = getattr(response, "text", "")
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    return body or ""


def _url(response, default: str) -> str:
    return str(getattr(response, "url", "") or default)


def _digest_token(session, base: str, timeout: float) -> str | None:
    """Respaldo: `GET /api/v1/cabinets/digest` -> `data.token`."""
    try:
        response = session.get(
            f"{base}{DIGEST_PATH}",
            headers={**NAV_HEADERS, "Accept": "application/json"},
            timeout=timeout,
        )
        if _status(response) >= 400:
            return None
        return extract_digest_token(response.json())
    except Exception:  # noqa: BLE001 - el respaldo nunca debe tapar el error real
        return None


def run_login(data: dict, session=None) -> dict:
    """Hace el login y devuelve el registro para `ssid.json`.

    `session` se inyecta en las pruebas (sin red). Lanza `LoginError` con el
    código de salida que corresponde al tipo de fallo.
    """
    email = str((data or {}).get("email") or "").strip()
    password = str((data or {}).get("password") or "")
    if not email or not password:
        raise LoginError(EXIT_USAGE, "faltan email/password del broker")

    base = str(data.get("base_url") or BASE_URL).rstrip("/")
    impersonate = str(data.get("impersonate") or os.environ.get("QB_IMPERSONATE") or DEFAULT_IMPERSONATE)
    user_agent = resolve_user_agent(data.get("user_agent"))
    try:
        timeout = float(data.get("timeout") or REQUEST_TIMEOUT)
    except (TypeError, ValueError):
        timeout = REQUEST_TIMEOUT
    proxy_url = build_proxy_url(
        data.get("proxy"), data.get("proxy_user"), data.get("proxy_pass")
    )

    if session is None:
        session = _build_session(impersonate, proxy_url, user_agent)
    else:
        _apply_user_agent(session, user_agent)

    started = time.time()
    try:
        home = session.get(f"{base}{HOME_PATH}", headers=dict(NAV_HEADERS), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - cualquier fallo de transporte/red
        raise LoginError(EXIT_NETWORK, f"no se pudo abrir {base}{HOME_PATH}: {exc}") from exc
    if _status(home) >= 400:
        raise LoginError(
            EXIT_NETWORK,
            f"{base}{HOME_PATH} respondió HTTP {_status(home)} (red o challenge): "
            "no se invalida el SSID guardado",
        )

    try:
        modal = session.get(
            f"{base}{MODAL_PATH}",
            headers={**NAV_HEADERS, "Referer": f"{base}{HOME_PATH}"},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        raise LoginError(EXIT_NETWORK, f"falló el modal de sign-in: {exc}") from exc
    if _status(modal) >= 400:
        raise LoginError(
            EXIT_NETWORK, f"el modal de sign-in respondió HTTP {_status(modal)}"
        )
    csrf = extract_csrf_token(_text(modal))
    if not csrf:
        raise LoginError(EXIT_NETWORK, "el modal de sign-in no trae el campo _token")

    # `remember` va como string: como entero no autenticaba (medido).
    form = {"_token": csrf, "email": email, "password": password, "remember": "1"}
    headers = {
        **FORM_HEADERS,
        "Referer": f"{base}/en/sign-in",
        "Origin": base,
    }
    try:
        response = session.post(f"{base}{SIGNIN_PATH}", data=form, headers=headers, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise LoginError(EXIT_NETWORK, f"falló el POST de sign-in: {exc}") from exc

    html = _text(response)
    if "keep_code" in html:
        raise LoginError(
            EXIT_AUTH,
            "Quotex pide código de verificación (2FA): hace falta 2FA manual, "
            "el login HTTP no lo resuelve",
        )

    source = "settings"
    token = extract_settings_token(html)
    if not token:
        source = "digest"
        token = _digest_token(session, base, timeout)
    if not token:
        final_url = _url(response, f"{base}{SIGNIN_PATH}")
        if "/sign-in" in final_url or _status(response) >= 400:
            raise LoginError(
                EXIT_AUTH,
                f"credenciales rechazadas: la sesión no se abrió (url final {final_url})",
            )
        raise LoginError(EXIT_AUTH, "no se pudo extraer el token de la sesión")

    try:
        is_demo = int(data.get("is_demo") or 0)
    except (TypeError, ValueError):
        is_demo = 0

    saved_at = time.time()
    return {
        "ssid": token,
        "ts": saved_at,
        "saved_at": saved_at,
        "is_demo": is_demo,
        "cookies": cookies_from_session(session),
        "user_agent": user_agent,
        "source": source,
        "elapsed_s": round(saved_at - started, 2),
    }


# --- CLI -------------------------------------------------------------------
def parse_args(argv: list[str]) -> dict:
    """Igual que `parseArgs` de bridge/lib/deps.js: `--json '{...}'` o `--k v`."""
    data: dict = {}
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--json" and index + 1 < len(argv):
            data.update(json.loads(argv[index + 1]))
            index += 2
            continue
        if token.startswith("--"):
            key = token[2:].replace("-", "_")
            if index + 1 < len(argv) and not argv[index + 1].startswith("--"):
                data[key] = argv[index + 1]
                index += 2
                continue
            data[key] = "true"
        index += 1
    return data


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        data = parse_args(args)
    except ValueError as exc:
        print(f"[login_http] payload inválido: {exc}", file=sys.stderr)
        return EXIT_USAGE

    out_path = data.get("out") or os.path.join(os.getcwd(), "data", "ssid.json")
    started = time.time()
    try:
        record = run_login(data)
    except LoginError as exc:
        print(f"[login_http] {exc}", file=sys.stderr)
        return exc.code
    except Exception as exc:  # noqa: BLE001 - desconocido: se trata como red,
        # para que el supervisor NO dé la sesión por inválida.
        print(f"[login_http] fallo inesperado: {exc}", file=sys.stderr)
        return EXIT_NETWORK

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.chmod(out_path, 0o600)
    print(
        json.dumps(
            {
                "ok": True,
                "ssid_len": len(record["ssid"]),
                "cookies": len(record["cookies"]),
                "source": record["source"],
                "out": out_path,
                "elapsed_ms": int((time.time() - started) * 1000),
            }
        )
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
