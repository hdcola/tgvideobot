# Multi-arch (linux/amd64, linux/arm64) image, published to ghcr.io/hdcola/tgvideobot
FROM python:3.12-slim

# ffmpeg (ffmpeg + ffprobe) for merging/transcoding; nodejs for yt-dlp-ejs (YouTube JS challenge solver)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
# Installs aiogram, httpx, pydantic-settings and yt-dlp[default] (includes yt-dlp-ejs)
RUN pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1 \
    DOWNLOAD_DIR=/app/data/downloads \
    ALLOWED_CHATS_FILE=/app/data/allowed_chats.json \
    ALLOWED_USERS_FILE=/app/data/allowed_users.json

RUN mkdir -p /app/data/downloads
VOLUME ["/app/data"]

CMD ["python", "-m", "tgvideobot.main"]
