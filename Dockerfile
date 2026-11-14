# ─── Stage 1: build the React/Vite frontend ───────────────────────────────────
FROM node:20-alpine AS builder

WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
# vite.config.js writes the build to ../backend/static (= /app/backend/static here)
RUN npm run build


# ─── Stage 2: Python runtime ─────────────────────────────────────────────────
FROM python:3.11-slim AS runtime

# git: requirements.txt pins dhanhq to a commit on GitHub
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./
COPY --from=builder /app/backend/static ./static/
COPY .env.example /app/.env.example
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# Everything that must survive a rebuild lives in /data (a volume):
#   /data/.env          settings + encrypted broker secrets (the app edits it)
#   /data/trading.db    trades, orders, event log
#   /data/.kite-terminal  encryption key and runtime files (HOME=/data)
# /app/.env is a link to /data/.env because the app reads and writes ./.env.
ENV HOME=/data \
    DATABASE_PATH=/data/trading.db \
    HOST=0.0.0.0 \
    PORT=8000 \
    PYTHONUNBUFFERED=1
RUN chmod -R a+rX /app \
 && ln -s /data/.env /app/.env \
 && chmod 755 /usr/local/bin/docker-entrypoint.sh \
 && groupadd --system --gid 999 app \
 && useradd  --system --uid 999 --gid app --home /data --no-create-home app

# HOST=0.0.0.0 is needed INSIDE the container so Docker can forward the port.
# docker-compose.yml publishes it on 127.0.0.1 only — keep it that way and put
# HTTPS (Caddy, nginx, Cloudflare Tunnel) in front.
EXPOSE 8000
VOLUME ["/data"]

# The entrypoint fixes /data ownership as root, then drops to the `app` user.
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "main.py"]
