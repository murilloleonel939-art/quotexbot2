#!/usr/bin/env bash
# Arranque local de quotexbot (sin Docker).
#
#   ./run.sh            # API + UI + motor en modo papel
#   QB_AUTOSTART=0 ./run.sh   # sólo API/UI
#
# Requisitos del entorno: Python 3.11 con fastapi/uvicorn/PyYAML/Pillow/websockets,
# Node 24 con puppeteer-core instalado globalmente, Chromium y Xvfb.
set -euo pipefail

cd "$(dirname "$0")"

PORT="${QB_APP_PORT:-8000}"
DISPLAY_NUM="${QB_DISPLAY:-:99}"
HOST="${QB_APP_HOST:-0.0.0.0}"

if [[ ! -f config.yaml ]]; then
  echo "AVISO: no hay config.yaml; se usan valores por defecto y variables de entorno." >&2
  echo "       Copia config.example.yaml -> config.yaml y rellena las credenciales." >&2
fi

# Chromium headful necesita un display X (Cloudflare rechaza headless).
# La detección va por el socket del display (igual que engine/supervisor.py) y
# no por `pgrep`: así no depende de procps y no intenta levantar un Xvfb
# duplicado cuando ya hay uno escuchando en ese display.
X_SOCKET="/tmp/.X11-unix/X${DISPLAY_NUM#:}"
if [[ -S "${X_SOCKET}" ]]; then
  echo "Xvfb ya presente en ${DISPLAY_NUM} (${X_SOCKET})"
else
  if command -v Xvfb >/dev/null 2>&1; then
    echo "levantando Xvfb ${DISPLAY_NUM}"
    Xvfb "${DISPLAY_NUM}" -screen 0 1366x900x24 >/dev/null 2>&1 &
    for _ in $(seq 1 40); do
      [[ -S "${X_SOCKET}" ]] && break
      sleep 0.25
    done
    if [[ ! -S "${X_SOCKET}" ]]; then
      echo "AVISO: Xvfb no levantó en ${DISPLAY_NUM}." >&2
    fi
  else
    echo "AVISO: Xvfb no está instalado; el bridge no podrá abrir Chromium headful." >&2
  fi
fi
export DISPLAY="${DISPLAY_NUM}"

mkdir -p data charts

echo "quotexbot en http://127.0.0.1:${PORT}/  (modo por defecto: papel)"
exec python3 -m uvicorn app.main:app --host "${HOST}" --port "${PORT}" --log-level info
