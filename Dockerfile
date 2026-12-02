FROM node:22-slim AS ui-builder

WORKDIR /build/ui

COPY ui/package.json ui/package-lock.json ./
RUN npm ci

COPY ui/tsconfig.json ui/vite.admin.config.ts ui/vite.player.config.ts ./
COPY ui/src ./src
RUN npm run typecheck && npm run build

# 插件各自维护自己的 client/ 前端源码，这里按约定自动发现并编译
COPY plugins /build/plugins
RUN for client_dir in /build/plugins/*/client; do \
        [ -f "$client_dir/package.json" ] || continue; \
        (cd "$client_dir" && npm ci && npm run typecheck && npm run build) || exit 1; \
        rm -rf "$client_dir/node_modules"; \
    done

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
    && chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}"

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
COPY README.md /app/README.md
COPY src /app/src
COPY tools /app/tools
COPY docs /app/docs
COPY config /app/config
COPY ui/public /app/ui/public

# 只拷贝构建阶段产出的前端文件与插件目录，最终镜像里不装 Node.js
COPY --from=ui-builder /build/plugins /app/plugins
COPY --from=ui-builder /build/ui/public/admin/bundle /app/ui/public/admin/bundle
COPY --from=ui-builder /build/ui/public/player/bundle /app/ui/public/player/bundle

RUN test -s /app/ui/public/admin/bundle/admin-app.js \
    && test -s /app/ui/public/admin/bundle/admin-app.css \
    && test -s /app/ui/public/player/bundle/player-app.js \
    && test -s /app/ui/public/player/bundle/player-app.css \
    && for client_dir in /app/plugins/*/client; do \
        [ -f "$client_dir/package.json" ] || continue; \
        plugin_dir="$(dirname "$client_dir")"; \
        test -s "$plugin_dir/assets/app.js" || exit 1; \
    done

RUN mkdir -p /app/data /app/logs
COPY data/game_icons.json /app/data/game_icons.json
RUN chown -R bot:bot /app/data /app/logs

USER bot

CMD ["python", "main.py"]
