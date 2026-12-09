# quotexbot — imagen con Python 3.11 + Node 24 + Chromium + Xvfb.
#
# El bridge Node necesita un navegador real (headful) para pasar Cloudflare, así
# que la imagen incluye Chromium y Xvfb. puppeteer-core y ws se instalan en la
# ruta global de Node, que bridge/lib/deps.js autodetecta (o QB_NODE_MODULES).
FROM node:24-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    QB_NODE_MODULES=/usr/local/lib/node_modules \
    QB_CHROME=/usr/local/bin/chrome-pw \
    QB_DISPLAY=:99 \
    QB_APP_PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-venv \
        xvfb xauth procps curl ca-certificates unzip \
        fonts-liberation fonts-freefont-ttf \
        libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libgbm1 \
        libasound2 libpangocairo-1.0-0 libxkbcommon0 libxcomposite1 libxdamage1 libxrandr2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip3 install --break-system-packages -r requirements.txt

# puppeteer-core + ws en la ruta global que usa el bridge.
RUN npm install -g puppeteer-core@latest ws@latest

# Chromium de Playwright: es EXACTAMENTE el binario que pasa Cloudflare en el
# entorno donde se capturó el protocolo. El Chromium de Debian y el chrome@stable
# de puppeteer quedaban en "Just a moment..." indefinidamente.
RUN npm install -g playwright@latest \
    && npx --yes playwright install chromium \
    && BIN="$(find /root/.cache/ms-playwright /ms-playwright -type f -name chrome -path '*chrome-linux*' 2>/dev/null | head -1)" \
    && test -n "$BIN" \
    && chmod +x "$BIN" \
    && ln -sf "$BIN" /usr/local/bin/chrome-pw \
    && "$BIN" --version

COPY . .

RUN mkdir -p data charts && chmod +x run.sh

EXPOSE 8000

# Xvfb + uvicorn. `run.sh` levanta Xvfb si no está corriendo.
CMD ["./run.sh"]
