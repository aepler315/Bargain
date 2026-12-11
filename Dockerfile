FROM ghcr.io/astral-sh/uv:0.11.26 AS uv
FROM python:3.12-slim

COPY --from=uv /uv /uvx /bin/
WORKDIR /app
ENV PYTHONUNBUFFERED=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock watchlist.yaml ./
RUN uv sync --locked --no-dev --no-install-project
COPY dealhunter ./dealhunter
ARG DH_INSTALL_EMBEDDINGS=0
RUN if [ "$DH_INSTALL_EMBEDDINGS" = 1 ]; then uv sync --locked --no-dev --no-editable --extra embeddings; else uv sync --locked --no-dev --no-editable; fi

EXPOSE 8080
CMD ["dh", "worker"]
