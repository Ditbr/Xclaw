FROM python:3.13-slim

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never

ARG PYPI_INDEX_URL=""
RUN pip install --no-cache-dir ${PYPI_INDEX_URL:+-i "$PYPI_INDEX_URL"} uv==0.13.6

COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
COPY config/ ./config/
COPY evals/ ./evals/
# Frozen sync uses the artifact URLs in the lockfile, so redirect them inside the image.
RUN <<'SH'
set -e
if [ -n "$PYPI_INDEX_URL" ]; then
    python - "$PYPI_INDEX_URL" <<'PY'
import sys
from pathlib import Path
from urllib.parse import urljoin

index = sys.argv[1].rstrip("/")
lock = Path("uv.lock")
lock.write_text(
    lock.read_text()
    .replace('registry = "https://pypi.org/simple"', f'registry = "{index}"')
    .replace("https://files.pythonhosted.org/packages/", urljoin(index + "/", "../packages/"))
)
PY
    export UV_DEFAULT_INDEX="$PYPI_INDEX_URL"
fi
uv sync --frozen --no-dev --extra llm --extra vec --extra feishu --extra qq --extra web --no-editable
SH

RUN groupadd --gid 10001 xclaw \
    && useradd --uid 10001 --gid xclaw --create-home xclaw \
    && install -d -o xclaw -g xclaw /app/data /app/vault

USER xclaw
EXPOSE 8000
CMD ["xclaw", "dashboard", "--host", "0.0.0.0", "--port", "8000"]
