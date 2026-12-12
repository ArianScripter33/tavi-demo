FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    TAVI_HOST=0.0.0.0

WORKDIR /app

RUN groupadd --system tavi && useradd --system --gid tavi --create-home tavi

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY db ./db
RUN uv sync --frozen --no-dev && chown -R tavi:tavi /app

USER tavi

EXPOSE 8000

CMD ["/app/.venv/bin/tavi-server"]
