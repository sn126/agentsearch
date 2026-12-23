# agentsearch backend image: api, LLM gateway, task worker and projector (choose by command).
# Build context: the repo root.  docker build -f deploy/prod/backend.Dockerfile -t agentsearch-backend .
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PYTHON=/usr/local/bin/python3.12
RUN pip install --no-cache-dir "uv==0.9.*"

WORKDIR /app
# Dependencies first (cached layer), then the code.
COPY backend/pyproject.toml backend/uv.lock backend/
COPY connectors/pyproject.toml connectors/uv.lock connectors/
RUN cd backend && uv sync --frozen --no-dev --no-install-project \
 && cd ../connectors && uv sync --frozen --no-dev --no-install-project
COPY backend/src backend/src
COPY connectors/src connectors/src
COPY evals/calibration.json evals/calibration.json
RUN cd backend && uv sync --frozen --no-dev \
 && cd ../connectors && uv sync --frozen --no-dev \
 && rm -rf /root/.cache

# Runtime: non-root; the connector runner calls `uv run --project /app/connectors`, which must not try to sync.
RUN useradd --system --uid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin agentsearch
ENV PATH=/app/backend/.venv/bin:$PATH UV_NO_SYNC=1 UV_FROZEN=1 UV_CACHE_DIR=/tmp/uv-cache \
    AS_CONNECTORS_PROJECT=/app/connectors AS_API_HOST=0.0.0.0
USER agentsearch
WORKDIR /app/backend
CMD ["python", "-m", "agentsearch.api"]
