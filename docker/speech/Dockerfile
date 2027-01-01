# The speech service: faster-whisper writes down, Piper reads aloud. See
# README.md. No model is in the image; they are mounted read-only at /models.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

LABEL org.opencontainers.image.title="mc-speech" \
      org.opencontainers.image.source="https://github.com/argyelan-ai/argyelan" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later AND GPL-3.0-or-later"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    ORT_DISABLE_TELEMETRY=1

WORKDIR /app
# Every package with its checksum. av < 17: faster-whisper 1.2.1 cannot read a
# single recording with a newer one.
COPY requirements.lock .
RUN pip install --require-hashes --no-deps --only-binary :all: -r requirements.lock
COPY server.py .

USER 10001:10001
EXPOSE 8585
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8585/health', timeout=4)"]
CMD ["python", "server.py"]
