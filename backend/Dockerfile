# Build context is the REPO ROOT (see .github/workflows/docker.yml):
# the official website lives in website/ and its build needs the
# character avatars from backend/app/static/photos/. Local build:
#   docker build -f backend/Dockerfile -t penpal-backend .

# Stage 1: build the static website (zero dependencies, Node >= 18).
# check.mjs is a hard gate: a red-line violation fails the image build.
FROM node:20-slim AS website
WORKDIR /build
COPY website ./website
COPY backend/app/static/photos ./backend/app/static/photos
RUN cd website && node scripts/build.mjs && node scripts/check.mjs

# Stage 2: backend runtime; the built site ships inside the image at
# app/static/website and is served by FastAPI at / (see app/main.py).
FROM python:3.12-slim

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/app ./app
# ^ includes app/static/photos/<PID>/*.jpg (30 final photos) — the
# image carries them; they must NOT live in the /app/data volume below.
COPY backend/data ./data
COPY --from=website /build/website/dist ./app/static/website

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
