FROM python:3.11-slim

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 worker

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=worker:worker server.py ./

USER worker

ENV PYTHONUNBUFFERED=1

EXPOSE 3100

# /health is bearer-gated when MS_ECHO_TOKEN is set — the in-container probe
# presents the same token so the healthcheck passes in both open and authed modes.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import os,urllib.request,sys; t=os.getenv('MS_ECHO_TOKEN'); h={'Authorization': f'Bearer {t}'} if t else {}; r=urllib.request.urlopen(urllib.request.Request('http://localhost:3100/health', headers=h), timeout=3); sys.exit(0 if r.status == 200 else 1)" || exit 1

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "3100"]
