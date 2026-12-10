FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first so a source change does not invalidate the install layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY src/ ./src/
COPY evals/ ./evals/
COPY tests/ ./tests/
COPY scripts/ ./scripts/
COPY pyproject.toml .

# The MCP server speaks over stdio, so it is the default entrypoint.
CMD ["python", "-m", "src.mcp_server.server"]
