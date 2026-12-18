FROM python:3.12-slim

RUN pip install --no-cache-dir uv==0.5.*
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY leadpipe ./leadpipe
COPY fakes ./fakes

RUN useradd -r app && chown -R app /app
USER app
