FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NIGHTBUS_DB=/data/nightbus.sqlite3 \
    NIGHTBUS_SAMPLES=/app/samples

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY nightbus ./nightbus
COPY samples ./samples

RUN mkdir -p /data && chown -R 1000:1000 /data /app
USER 1000:1000

EXPOSE 8000

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "--timeout", "60", "app:app"]
