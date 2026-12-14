FROM node:22-slim AS ui-builder

WORKDIR /build/ui

COPY ui/package.json ui/package-lock.json ./
RUN npm ci

COPY ui/tsconfig.json ui/vite.admin.config.ts ui/vite.player.config.ts ./
COPY ui/src ./src
RUN npm run typecheck && npm run build

FROM python:3.11-slim AS ncm-download

WORKDIR /build
COPY tools/install_ncm.py .
RUN python install_ncm.py

FROM debian:bookworm-slim AS netease-api

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ncm-download /build/bin/ncm-server /usr/local/bin/ncm-server
ENV NCM_HOST=0.0.0.0 NCM_PORT=3000
USER nobody
HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
    CMD curl -fsS http://127.0.0.1:3000/ || exit 1
ENTRYPOINT ["/usr/local/bin/ncm-server"]

FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    BOT_REDIS_HOST=redis

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}" \
    && rm -rf /var/lib/apt/lists/*

ARG BOT_UID=1000
ARG BOT_GID=1000
RUN test "${BOT_UID}" -gt 0 && test "${BOT_GID}" -gt 0 \
    && groupadd --non-unique --gid "${BOT_GID}" bot \
    && useradd --non-unique --uid "${BOT_UID}" --gid "${BOT_GID}" \
        --home-dir /home/bot --create-home --shell /usr/sbin/nologin bot \
    && mkdir -p /home/bot/.cache /home/bot/.config \
        /home/bot/.local/share /home/bot/.runtime \
    && chown -R bot:bot /home/bot \
    && chmod 700 /home/bot/.runtime

ENV HOME=/home/bot \
    XDG_CACHE_HOME=/home/bot/.cache \
    XDG_CONFIG_HOME=/home/bot/.config \
    XDG_DATA_HOME=/home/bot/.local/share \
    XDG_RUNTIME_DIR=/home/bot/.runtime

COPY main.py /app/main.py
COPY src /app/src
COPY config /app/config
COPY ui/public /app/ui/public

# 只拷贝构建阶段产出的前端文件，最终镜像里不装 Node.js；插件按需从云端下载到 /app/data/plugins
COPY --from=ui-builder /build/ui/public/admin/bundle /app/ui/public/admin/bundle
COPY --from=ui-builder /build/ui/public/player/bundle /app/ui/public/player/bundle

RUN test -s /app/ui/public/admin/bundle/admin-app.js \
    && test -s /app/ui/public/admin/bundle/admin-app.css \
    && test -s /app/ui/public/player/bundle/player-app.js \
    && test -s /app/ui/public/player/bundle/player-app.css

RUN mkdir -p /app/data/plugins /app/logs
COPY data/game_icons.json /app/data/game_icons.json
RUN chown -R bot:bot /app/config /app/data /app/logs

USER bot

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"

CMD ["python", "main.py"]
