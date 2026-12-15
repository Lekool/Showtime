FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/curtaincall.db

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir . && \
    groupadd --system curtaincall && \
    useradd --system --gid curtaincall --create-home curtaincall && \
    mkdir -p /app/data && \
    chown -R curtaincall:curtaincall /app

USER curtaincall

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4)" || exit 1

CMD ["uvicorn", "curtaincall.web.app:get_default_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
