FROM python:3.11-slim

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 worker

# Dependency layer — cached until requirements.txt changes
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=worker:worker worker.py health.py ./

USER worker

ENV PYTHONUNBUFFERED=1 \
    LOG_LEVEL=INFO \
    HEALTH_FILE=/tmp/echo-service.alive

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python3 /app/health.py || exit 1

STOPSIGNAL SIGTERM

ENTRYPOINT ["python3"]
CMD ["worker.py"]
