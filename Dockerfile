FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv HIGHBARR_CONFIG=/config HIGHBARR_PORT=7676 PUID=99 PGID=100
LABEL org.opencontainers.image.source="https://github.com/ghzgod/highbarr" \
      org.opencontainers.image.description="Filters Radarr and Sonarr import lists by ratings" \
      org.opencontainers.image.licenses="GPL-3.0-only"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY highbarr ./highbarr
COPY static ./static
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh && mkdir -p /config
EXPOSE 7676
VOLUME /config
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('HIGHBARR_PORT','7676')+'/login')"
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
