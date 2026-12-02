FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /srv
COPY requirements.txt requirements-postgres.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-postgres.txt
COPY app/ ./app/

EXPOSE 8080
# La idempotencia vive en la base de datos (restricciones únicas), así que se puede escalar a varias instancias.
CMD ["sh", "-c", "uvicorn app.main:app_produccion --factory --host 0.0.0.0 --port ${PORT}"]
