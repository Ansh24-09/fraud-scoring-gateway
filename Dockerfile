FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PROMETHEUS_MULTIPROC_DIR=/tmp/prom WORKERS=2 \
    LEDGER_SPILL_PATH=/var/lib/gateway/ledger_spill.jsonl
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY gateway/ gateway/
COPY models/ models/

# /app belongs to root, so the ledger needs its own writable directory to spill to.
RUN useradd --uid 10001 app && install -d -o app /var/lib/gateway
USER app
EXPOSE 8000
CMD ["sh", "-c", "rm -rf $PROMETHEUS_MULTIPROC_DIR && mkdir -p $PROMETHEUS_MULTIPROC_DIR && env -u PROMETHEUS_MULTIPROC_DIR python -m gateway.auth && exec uvicorn gateway.app:app --host 0.0.0.0 --port 8000 --workers $WORKERS --loop uvloop --http httptools --no-access-log"]
