FROM python:3.13-slim AS build
RUN pip install --no-cache-dir uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY scripts/prepare_embedding_model.py scripts/
RUN uv run --no-project --with onnx --with onnxruntime python scripts/prepare_embedding_model.py

FROM python:3.13-slim
WORKDIR /app
RUN useradd --system tomato
# Only the default command uses it, when REDIS_URL is not set.
RUN apt-get update && apt-get install -y --no-install-recommends redis-server && rm -rf /var/lib/apt/lists/*
COPY --from=build /app/.venv .venv
COPY --from=build /app/models models
COPY . .
ENV PATH=/app/.venv/bin:$PATH PYTHONPATH=/app PYTHONUNBUFFERED=1
USER tomato
EXPOSE 8080
CMD ["sh", "-c", "[ -n \"$REDIS_URL\" ] || redis-server --save '' --dir /tmp --daemonize yes --loglevel warning --maxmemory 60mb; export PORT=${PORT:-8080}; export GATEWAY_URL=http://127.0.0.1:$PORT CONTROL_URL=http://127.0.0.1:$PORT; exec uvicorn tomato.allinone:app --host 0.0.0.0 --port $PORT"]
