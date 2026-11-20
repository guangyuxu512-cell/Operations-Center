FROM python:3.12-slim

WORKDIR /app
COPY backend/ /app/
# Allow deployment to use a reachable package index without changing dependencies.
ARG PIP_INDEX_URL
RUN pip install --no-cache-dir . && useradd --system --uid 10001 --create-home operations \
    && mkdir -p /app/state && chown operations:operations /app/state
USER operations
ENV PYTHONUNBUFFERED=1 OPS_STATE_DIR=/app/state
EXPOSE 18521
CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "18521"]
