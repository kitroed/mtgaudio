FROM python:3.13-slim
WORKDIR /app

# ffmpeg converts uploaded and recorded readings to MP3.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY static/ static/

# Same UID/GID as the host user that owns ./data, so the bind mount is writable.
ARG UID=1000
ARG GID=1000
RUN groupadd --system --gid "$GID" app \
 && useradd --system --create-home --uid "$UID" --gid "$GID" app
USER app

ENV MTG_AUDIO_DATA=/data \
    MTG_AUDIO_REQUIRE_TOKEN=1

EXPOSE 8000

# All state is on disk with atomic writes, so several workers are fine.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--access-logfile", "-", "app:app"]
