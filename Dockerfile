FROM ghcr.io/astral-sh/uv:0.13.0-python3.13-trixie-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

# dependencies first, so code changes don't reinstall them
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY README.md avatar.png ./
COPY src ./src
RUN uv sync --frozen --no-dev

RUN useradd --create-home --uid 1000 bot && mkdir /data && chown bot /data
USER bot

ENV DATABASE=/data/links.db
CMD ["/app/.venv/bin/straftat-rank-bot"]
