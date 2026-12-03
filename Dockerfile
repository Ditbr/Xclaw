FROM python:3.13-slim

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never

RUN pip install --no-cache-dir uv==0.13.6

COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
COPY config/ ./config/
COPY evals/ ./evals/
RUN uv sync --frozen --no-dev --extra llm --extra vec --extra feishu --extra web --no-editable

RUN groupadd --gid 10001 xclaw \
    && useradd --uid 10001 --gid xclaw --create-home xclaw \
    && install -d -o xclaw -g xclaw /app/data /app/vault

USER xclaw
EXPOSE 8000
CMD ["xclaw", "dashboard", "--host", "0.0.0.0", "--port", "8000"]
