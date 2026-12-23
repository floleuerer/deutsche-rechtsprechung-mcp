FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# Install dependencies first for better Docker layer caching
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy project files and install the package
COPY README.md LICENSE ./
COPY src/ ./src/
COPY mcp/start.sh ./start.sh
RUN chmod +x ./start.sh \
    && uv sync --frozen --no-dev --no-editable

ENV HOST=0.0.0.0 \
    PORT=8002 \
    TRANSPORT=streamable-http \
    MCP_PATH=/mcp \
    MCP_STATELESS=true

EXPOSE 8002

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8002\")}/health', timeout=3)" || exit 1

CMD ["./start.sh"]
