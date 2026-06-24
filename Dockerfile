FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1 UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-cache
COPY server.py auth.py ./

RUN useradd --create-home --uid 10001 app
USER app

# Dependencies are installed at build time; don't sync again at startup.
ENV UV_NO_SYNC=1 MCP_TRANSPORT=http MCP_HOST=0.0.0.0
EXPOSE 8000
CMD ["uv", "run", "--frozen", "server.py"]
