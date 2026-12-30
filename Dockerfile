# --- build the React UI ---
FROM node:22-alpine AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# --- the app ---
# Pin the base image by digest before a release build (docker buildx imagetools inspect python:3.12-slim-bookworm).
FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py ftp_client.py mqtt_watch.py tunnel_client.py processing.py store.py service.py webapp.py internal_delete.py ./
COPY --from=ui /ui/dist ./frontend/dist

# Runs as an unprivileged user. The stack sets the user (user: in the compose file). Only /data, /timelapse and /tmp are written.
USER 1000:1000
ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    TLM_DATA_DIR=/data \
    TLM_VIDEOS_DIR=/timelapse \
    TLM_IMPORT_CONFIG=/config/config.json
VOLUME ["/timelapse", "/data"]
EXPOSE 8080

# The web app. The command-line tool is still inside the image: python main.py --help
# Behind the HTTPS reverse proxy (NPM) the forwarded scheme and client address are used
# (cookies Secure, redirects https). Only the container port is published; trust the proxy header.
CMD ["uvicorn", "webapp:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "*"]
