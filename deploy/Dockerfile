FROM python:3.11-slim

WORKDIR /srv/secverse

RUN pip install --no-cache-dir cryptography

COPY app/__init__.py app/__init__.py
COPY app/dispatch.py app/dispatch.py
COPY app/handover_protocol.py app/handover_protocol.py
COPY app/map_services.py app/map_services.py
COPY app/storage.py app/storage.py
COPY app/triage_protocols.py app/triage_protocols.py
COPY app/transfer_relay.py app/transfer_relay.py
COPY app/hospital_inbox.html app/hospital_inbox.html
COPY app/hospital_inbox.css app/hospital_inbox.css
COPY app/hospital_inbox.js app/hospital_inbox.js

VOLUME ["/srv/secverse/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)" || exit 1

CMD ["python", "-m", "app.transfer_relay", "--bind", "0.0.0.0", "--port", "8765", "--database", "/srv/secverse/data/relay.sqlite3", "--production", "--live-network", "--prefetch-tiles"]
