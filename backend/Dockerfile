FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# ^ includes app/static/photos/<PID>/*.jpg (30 final photos) — the
# image carries them; they must NOT live in the /app/data volume below.
COPY data ./data

# Data (SQLite + encryption key) lives in /app/data — mount a volume over it.
VOLUME ["/app/data"]

ENV DATA_DIR=/app/data
ENV PORT=7000
# Commit this image was built from (CI passes --build-arg
# BUILD_SHA=<github.sha>); /api/v1/health reports it as build_sha.
# Compose may override via PENPAL_BUILD_SHA=${IMAGE_TAG}. Empty
# for a plain local build -> health reports "unknown".
ARG BUILD_SHA=""
ENV PENPAL_BUILD_SHA=${BUILD_SHA}

EXPOSE 7000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7000}"]
